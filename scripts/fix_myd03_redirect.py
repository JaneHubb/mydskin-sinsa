"""`www/new/01_myd/myd_03.php` 신사점 301 리다이렉트 주소 통일

메인 사이트(`http://www.mydskin.co.kr/`)의 '신사점' 버튼이 여는
`www/new/01_myd/myd_03.php` 가 지금 `https://mydcompany.cafe24.com/sinsa/` 로
301 리다이렉트한다. 이 파일 안의 이동 주소 **한 곳만** `http://www.mydskin.co.kr/sinsa/`
로 바꾼다. `www/new/` 안의 다른 파일은 읽지도 쓰지도 않는다(목록 조회도 하지 않는다).

사용법 (맥 터미널, 저장소 루트에서):
  python3 scripts/fix_myd03_redirect.py --dry-run   # 내려받아 치환 결과만 확인 (업로드 안 함)
  python3 scripts/fix_myd03_redirect.py             # 백업 → 치환 → 업로드 → 301 검증
  python3 scripts/fix_myd03_redirect.py --verify    # 접속 없이 라이브 301·Location 만 확인
  python3 scripts/fix_myd03_redirect.py --restore   # 가장 최근 백업 원본으로 되돌리기

원본은 `backups/cafe24_myd03_YYYYMMDD/myd_03.php` 에 **바이트 그대로** 남는다
(같은 날 다시 실행해 폴더가 이미 있으면 `cafe24_myd03_YYYYMMDD_HHMMSS` 로 새로 만든다).
치환은 문자열이 아니라 바이트(`b"…"`) 단위로 하므로 EUC-KR 등 파일 인코딩을 건드리지 않는다.
같은 주소가 여러 곳에서 나오면 기본은 중단하고 위치만 보여준다(`--all` 로 전부 치환).

`.env` 접속 값(CAFE24_HOST·CAFE24_USER·CAFE24_PASSWORD·CAFE24_PORT, `CAFE24_FTP_*` 이름도 허용)과
SFTP 우선 + FTP 폴백(포트 3822) 방식은 `scripts/switch_sinsa_mydskin.py` 와 같다.
paramiko 가 없으면 FTP 로 자동 전환한다.
"""
from __future__ import annotations

import argparse
import datetime as dt
import ftplib
import hashlib
import http.client
import io
import json
import os
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent

# 원격 경로(로그인 위치 기준). 브리프는 앞의 경로이며, 없을 때만 뒤를 시도한다.
REMOTE_PRIMARY = "www/new/01_myd/myd_03.php"
REMOTE_FALLBACK = "new/01_myd/myd_03.php"

# 라이브 확인: 리다이렉트를 따라가지 않고 301 헤더만 본다.
CHECK_HOST = "www.mydskin.co.kr"
CHECK_PATH = "/new/01_myd/myd_03.php?pageNum=01&subNum=03"
EXPECT_LOCATION = "http://www.mydskin.co.kr/sinsa/"

# 바꿀 표기와 새 표기(둘 다 바이트). 슬래시 있는 쪽을 먼저 바꾼다.
OLD_WITH_SLASH = b"https://mydcompany.cafe24.com/sinsa/"
NEW_WITH_SLASH = b"http://www.mydskin.co.kr/sinsa/"
OLD_NO_SLASH = b"https://mydcompany.cafe24.com/sinsa"
NEW_NO_SLASH = b"http://www.mydskin.co.kr/sinsa"
OLD_HOST = b"mydcompany.cafe24.com"

MAX_BYTES = 5 * 1024 * 1024          # 이보다 큰 파일은 예상 밖이므로 손대지 않는다
UA = "Mozilla/5.0 (geo-myd03-redirect)"


# ---------------------------------------------------------------- .env
def _load_env(path: Path) -> None:
    """`run._load_env` 와 같은 규칙: `KEY=VALUE`, ` #` 뒤 주석 제거, 기존 환경변수 우선."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split(" #", 1)[0].strip()
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            if v.strip():
                os.environ.setdefault(k.strip(), v.strip())


def _env(*names: str, default: str | None = None) -> str | None:
    for n in names:
        v = os.getenv(n)
        if v is not None and v.strip():
            return v.strip().strip('"').strip("'")
    return default


def _creds() -> dict:
    host = _env("CAFE24_FTP_HOST", "CAFE24_HOST")
    user = _env("CAFE24_FTP_USER", "CAFE24_USER")
    pw = _env("CAFE24_FTP_PASS", "CAFE24_PASSWORD")
    missing = [k for k, v in (("CAFE24_HOST", host), ("CAFE24_USER", user), ("CAFE24_PASSWORD", pw)) if not v]
    if missing:
        sys.exit(
            "`.env` 에 접속 정보가 없습니다: " + ", ".join(missing) + "\n"
            "  예) CAFE24_HOST=mydcompany.cafe24.com\n"
            "      CAFE24_USER=<카페24 FTP 아이디>\n"
            "      CAFE24_PASSWORD=<카페24 FTP 비밀번호>\n"
            "      CAFE24_PORT=3822"
        )
    return {
        "host": host,
        "user": user,
        "pw": pw,
        "port": int(_env("CAFE24_FTP_PORT", "CAFE24_PORT", default="3822")),
        "protocol": (_env("CAFE24_PROTOCOL", default="sftp") or "sftp").lower(),
        "tls": _env("CAFE24_FTP_TLS", default="0") == "1",
        "key_file": _env("CAFE24_KEY_FILE"),
    }


# ---------------------------------------------------------------- 전송 계층
class SftpTransport:
    """paramiko SFTP — read/put/close 만 쓴다(목록 조회 없음)."""

    name = "SFTP"

    def __init__(self, host: str, port: int, user: str, pw: str, key_file: str | None = None) -> None:
        import paramiko

        self.ssh = paramiko.SSHClient()
        self.ssh.load_system_host_keys()
        self.ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        self.ssh.connect(host, port=port, username=user, password=pw,
                         key_filename=key_file or None, timeout=20,
                         allow_agent=False, look_for_keys=False)
        self.sftp = self.ssh.open_sftp()

    def read(self, path: str) -> bytes:
        with self.sftp.open(path, "rb") as f:
            return f.read()

    def put(self, path: str, data: bytes) -> None:
        with self.sftp.open(path, "wb") as f:
            f.write(data)

    def close(self) -> None:
        try:
            self.sftp.close()
        finally:
            self.ssh.close()


class FtpTransport:
    """ftplib(FTP/FTPS) — read/put/close 만 쓴다(목록 조회 없음)."""

    def __init__(self, host: str, port: int, user: str, pw: str, tls: bool = False) -> None:
        self.name = "FTPS" if tls else "FTP"
        for attempt in range(3):
            try:
                self.ftp = ftplib.FTP_TLS() if tls else ftplib.FTP()
                self.ftp.connect(host, port, timeout=30)
                self.ftp.login(user, pw)
                if tls:
                    self.ftp.prot_p()
                self.ftp.set_pasv(True)
                return
            except (ftplib.error_temp, OSError) as exc:
                if attempt == 2:
                    raise
                print(f"  {self.name} 접속 재시도 {attempt + 1}/2 ({exc})")
                time.sleep(2)

    def read(self, path: str) -> bytes:
        buf = io.BytesIO()
        self.ftp.retrbinary(f"RETR {path}", buf.write)
        return buf.getvalue()

    def put(self, path: str, data: bytes) -> None:
        self.ftp.storbinary(f"STOR {path}", io.BytesIO(data))

    def close(self) -> None:
        try:
            self.ftp.quit()
        except ftplib.all_errors:
            try:
                self.ftp.close()
            except ftplib.all_errors:
                pass


def _connect(c: dict):
    """SFTP 우선, 실패하면 FTP(포트 21 포함) 폴백."""
    tried: list[str] = []
    if c["protocol"] != "ftp":
        try:
            print(f"SFTP 접속: {c['host']}:{c['port']} ({c['user']}) ...")
            return SftpTransport(c["host"], c["port"], c["user"], c["pw"], c["key_file"])
        except Exception as exc:  # paramiko 미설치·인증 실패·타임아웃 모두 FTP로 넘어간다
            tried.append(f"SFTP({type(exc).__name__}: {exc})")
            print(f"  SFTP 접속 실패 → FTP로 재시도: {type(exc).__name__}: {exc}")
    for port in dict.fromkeys([c["port"], 21]):          # 순서 유지·중복 제거
        for tls in ([True, False] if c["tls"] else [False, True]):
            label = "FTPS" if tls else "FTP"
            try:
                print(f"{label} 접속: {c['host']}:{port} ({c['user']}) ...")
                return FtpTransport(c["host"], port, c["user"], c["pw"], tls=tls)
            except Exception as exc:
                tried.append(f"{label}:{port}({type(exc).__name__}: {exc})")
                print(f"  {label} 접속 실패: {type(exc).__name__}: {exc}")
    sys.exit("접속하지 못했습니다:\n  " + "\n  ".join(tried) +
             "\n`.env` 의 호스트·포트(3822)·아이디·비밀번호를 확인하세요.")


# ---------------------------------------------------------------- 치환
def rewrite(data: bytes) -> tuple[bytes, int, int]:
    """(바뀐 바이트, 슬래시 있는 표기 치환 수, 슬래시 없는 표기 치환 수)"""
    n1 = data.count(OLD_WITH_SLASH)
    out = data.replace(OLD_WITH_SLASH, NEW_WITH_SLASH)
    n2 = out.count(OLD_NO_SLASH)
    out = out.replace(OLD_NO_SLASH, NEW_NO_SLASH)
    return out, n1, n2


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _preview(chunk: bytes, width: int = 160) -> str:
    """표시용으로만 디코딩한다(파일 자체는 바이트 그대로 다룬다)."""
    try:
        text = chunk.decode("utf-8")
    except UnicodeDecodeError:
        text = chunk.decode("euc-kr", "replace")
    flat = " ".join(text.split())
    return flat if len(flat) <= width else flat[:width] + "…"


def snippets(data: bytes, needle: bytes, width: int = 90, limit: int = 5) -> list[str]:
    """needle 주변 문맥을 (바이트 위치 포함) 문자열로 돌려준다."""
    out: list[str] = []
    start = 0
    while len(out) < limit:
        pos = data.find(needle, start)
        if pos < 0:
            break
        out.append(f"@{pos:,} …{_preview(data[max(0, pos - width):pos + len(needle) + width])}…")
        start = pos + len(needle)
    return out


def _leftover_sinsa(data: bytes) -> list[str]:
    """치환 후에도 남은 `mydcompany.cafe24.com` 중 sinsa 로 가는 것(진짜 문제)."""
    hits: list[str] = []
    start = 0
    while True:
        pos = data.find(OLD_HOST, start)
        if pos < 0:
            return hits
        if b"sinsa" in data[max(0, pos - 20):pos + 60]:
            hits.append(f"@{pos:,} …{_preview(data[max(0, pos - 90):pos + 120])}…")
        start = pos + len(OLD_HOST)


def change_windows(original: bytes, width: int = 70, limit: int = 5) -> list[tuple[str, str]]:
    """치환되는 구간의 (전, 후) 문맥 쌍 — 같은 구간을 두 번 보여주지 않는다."""
    pairs: list[tuple[str, str]] = []
    for needle in (OLD_WITH_SLASH, OLD_NO_SLASH):
        start = 0
        while len(pairs) < limit:
            pos = original.find(needle, start)
            if pos < 0:
                break
            start = pos + len(needle)
            if needle is OLD_NO_SLASH and original.startswith(OLD_WITH_SLASH, pos):
                continue                     # 슬래시 있는 표기에서 이미 처리
            before = original[max(0, pos - width):pos + len(needle) + width]
            after = before.replace(OLD_WITH_SLASH, NEW_WITH_SLASH).replace(OLD_NO_SLASH, NEW_NO_SLASH)
            pairs.append((_preview(before), _preview(after)))
    return pairs


# ---------------------------------------------------------------- 백업
def _backup_dir() -> Path:
    base = ROOT / "backups" / f"cafe24_myd03_{dt.datetime.now():%Y%m%d}"
    if base.exists():
        base = ROOT / "backups" / f"cafe24_myd03_{dt.datetime.now():%Y%m%d_%H%M%S}"
    return base


def _latest_backup() -> Path | None:
    root = ROOT / "backups"
    if not root.exists():
        return None
    found = sorted((p for p in root.glob("cafe24_myd03_*") if (p / "myd_03.php").is_file()),
                   key=lambda p: p.name)
    return found[-1] if found else None


# ---------------------------------------------------------------- 라이브 확인
def _target_ok(location: str, expected: str) -> bool:
    got, want = urlsplit(location.strip()), urlsplit(expected)
    return (got.scheme.lower() == want.scheme.lower()
            and got.netloc.lower() == want.netloc.lower()
            and got.path == want.path
            and not got.query and not got.fragment)


def _request_once(path: str) -> tuple[object, str]:
    conn = http.client.HTTPConnection(CHECK_HOST, 80, timeout=20)
    try:
        conn.request("GET", path, headers={"User-Agent": UA,
                                           "Cache-Control": "no-cache, no-store",
                                           "Pragma": "no-cache"})
        resp = conn.getresponse()
        status = resp.status
        location = (resp.getheader("Location") or "").strip()
        resp.read()
        return status, location
    except Exception as exc:  # noqa: BLE001
        return f"{type(exc).__name__}: {exc}", ""
    finally:
        conn.close()


def http_check(expected: str = EXPECT_LOCATION, tries: int = 3, delay: float = 3.0) -> bool:
    """리다이렉트를 따라가지 않고 상태 코드·Location 만 확인한다."""
    print(f"\n라이브 확인 (리다이렉트 미추적)\n  GET http://{CHECK_HOST}{CHECK_PATH}")
    status, location = "", ""
    for i in range(tries):
        path = CHECK_PATH if i == 0 else f"{CHECK_PATH}&_={int(time.time())}"
        status, location = _request_once(path)
        if status == 301 and _target_ok(location, expected):
            print(f"  [OK] {status} · Location: {location}")
            return True
        if i < tries - 1:
            time.sleep(delay)          # 업로드 직후 캐시·반영 지연 대비
    print(f"  [NG] {status} · Location: {location or '(없음)'}")
    print(f"       기대값: 301 · Location: {expected}")
    print("       서버 캐시·반영 지연이면 1~2분 뒤 --verify 로 다시 확인하세요.")
    return False


# ---------------------------------------------------------------- 원격 읽기/쓰기
def _fetch_original(t) -> tuple[str, bytes]:
    errors: list[str] = []
    for remote in (REMOTE_PRIMARY, REMOTE_FALLBACK):
        try:
            data = t.read(remote)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{remote} ({type(exc).__name__})")
            print(f"  [읽기 실패] {remote}: {type(exc).__name__}")
            continue
        if len(data) > MAX_BYTES:
            sys.exit(f"{remote} 가 {len(data):,} bytes 로 예상보다 큽니다. 손대지 않습니다.")
        return remote, data
    sys.exit("원격 파일을 읽지 못했습니다: " + " / ".join(errors))


def _upload(t, remote: str, data: bytes) -> bool:
    t.put(remote, data)
    back = b""
    for _ in range(3):
        time.sleep(1)
        try:
            back = t.read(remote)
        except Exception as exc:  # noqa: BLE001
            print(f"  (다시 읽기 실패: {type(exc).__name__})")
            continue
        if back == data:
            return True
    print(f"  경고: 다시 읽은 내용이 올린 내용과 다릅니다 ({len(back):,} bytes).")
    return False


# ---------------------------------------------------------------- 동작
def run_apply(dry_run: bool, allow_all: bool) -> int:
    _load_env(ROOT / ".env")
    t = _connect(_creds())
    try:
        print(f"\n[1/4] 원본 내려받기 — {REMOTE_PRIMARY}")
        remote, original = _fetch_original(t)
        print(f"  ({t.name}) {remote} · {len(original):,} bytes · sha256 {sha256(original)}")

        new, n1, n2 = rewrite(original)
        hits = n1 + n2
        print(f"  치환 대상: {hits}곳 (슬래시 있음 {n1} · 슬래시 없음 {n2})")

        if hits == 0:
            if NEW_WITH_SLASH in original:
                print("  이미 http://www.mydskin.co.kr/sinsa/ 로 바뀌어 있습니다. 업로드하지 않습니다.")
                return 0 if http_check() else 1
            print("  바꿀 주소를 찾지 못했습니다. 파일 안의 cafe24 표기를 보여드립니다(업로드 안 함):")
            for line in snippets(original, OLD_HOST) or ["  (cafe24 표기 없음)"]:
                print(f"    {line}")
            return 1

        if hits > 1 and not allow_all:
            print(f"  같은 주소가 {hits}곳입니다. 브리프는 '한 곳만' 이므로 중단합니다"
                  " (전부 바꾸려면 --all).")
            for line in snippets(original, OLD_WITH_SLASH, limit=8):
                print(f"    {line}")
            return 1

        leftovers = _leftover_sinsa(new)
        if leftovers:
            print("  치환 후에도 cafe24 sinsa 주소가 남아 있습니다. 중단합니다(업로드 안 함):")
            for line in leftovers:
                print(f"    {line}")
            return 1

        rest = new.count(OLD_HOST)
        if rest:
            print(f"  참고: sinsa 로 가지 않는 카페24 표기 {rest}곳은 그대로 둡니다.")

        print("\n[2/4] 바뀔 부분")
        for before, after in change_windows(original):
            print(f"    - …{before}…")
            print(f"    + …{after}…")

        if dry_run:
            print("\n[3/4] --dry-run: 백업·업로드를 하지 않았습니다.")
            print("[4/4] 건너뜀 (라이브 확인은 --verify)")
            return 0

        bdir = _backup_dir()
        bdir.mkdir(parents=True, exist_ok=True)
        (bdir / "myd_03.php").write_bytes(original)          # 원본 바이트 그대로
        (bdir / "_manifest.json").write_text(json.dumps({
            "created_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "remote": remote,
            "transport": t.name,
            "bytes_before": len(original),
            "sha256_before": sha256(original),
            "bytes_after": len(new),
            "sha256_after": sha256(new),
            "replaced": {"with_slash": n1, "no_slash": n2},
            "old": [OLD_WITH_SLASH.decode(), OLD_NO_SLASH.decode()],
            "new": [NEW_WITH_SLASH.decode(), NEW_NO_SLASH.decode()],
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n[3/4] 원본 백업 → {bdir.relative_to(ROOT)} (myd_03.php, 바이트 그대로)")

        print(f"  업로드: {remote} · {len(new):,} bytes · sha256 {sha256(new)}")
        if not _upload(t, remote, new):
            print("  업로드 결과가 원본과 다릅니다. 백업 폴더에서 --restore 로 되돌릴 수 있습니다.")
            return 1
        print("  [OK] 업로드 후 다시 읽은 내용 일치")

        print("\n[4/4] 라이브 검증")
        ok = http_check()
        print(f"\n백업: {bdir.relative_to(ROOT)}  (되돌리기: --restore)")
        return 0 if ok else 1
    finally:
        t.close()


def run_restore() -> int:
    bdir = _latest_backup()
    if bdir is None:
        print("복원할 백업이 없습니다: backups/cafe24_myd03_*/myd_03.php")
        return 1
    data = (bdir / "myd_03.php").read_bytes()
    print(f"복원 원본: {bdir.relative_to(ROOT)}/myd_03.php · {len(data):,} bytes · sha256 {sha256(data)}")

    _load_env(ROOT / ".env")
    t = _connect(_creds())
    try:
        remote, current = _fetch_original(t)
        print(f"  현재 원격({t.name}): {remote} · {len(current):,} bytes · sha256 {sha256(current)}")
        if current == data:
            print("  이미 백업 원본과 같습니다. 업로드하지 않습니다.")
            return 0
        if not _upload(t, remote, data):
            print("  복원 업로드 결과가 다릅니다.")
            return 1
        print("  [OK] 백업 원본으로 되돌렸습니다.")
    finally:
        t.close()
    return 0 if http_check("https://mydcompany.cafe24.com/sinsa/") else 1


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="myd_03.php 신사점 301 주소를 http://www.mydskin.co.kr/sinsa/ 로 통일")
    ap.add_argument("--dry-run", action="store_true", help="내려받아 치환 결과만 확인(백업·업로드 안 함)")
    ap.add_argument("--verify", action="store_true", help="접속 없이 라이브 301·Location 만 확인")
    ap.add_argument("--restore", action="store_true", help="가장 최근 백업 원본으로 되돌리기")
    ap.add_argument("--all", action="store_true", help="같은 주소가 여러 곳이면 전부 치환(기본은 중단)")
    args = ap.parse_args(argv)

    if args.verify:
        return 0 if http_check() else 1
    if args.restore:
        return run_restore()
    return run_apply(dry_run=args.dry_run, allow_all=args.all)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
