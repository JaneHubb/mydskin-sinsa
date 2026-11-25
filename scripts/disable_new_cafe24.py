"""카페24 구버전 사이트 `www/new/` 비활성화 (백업 → 이름 변경 → HTTP 확인).

`https://mydcompany.cafe24.com/new/` 가 지금 HTTP 200(0바이트)로 남아 검색엔진·AI에
빈 페이지가 노출된다. 이 스크립트는 **삭제하지 않고** 디렉터리 이름만 바꿔
`www/new` → `www/_disabled_new` 로 즉시 접근을 막는다(마음에 안 들면 되돌리기 가능).

사용법 (맥 터미널, 저장소 루트에서):
  python3 scripts/disable_new_cafe24.py --dry-run   # 접속·파일 목록·백업만 (이름 변경 안 함)
  python3 scripts/disable_new_cafe24.py             # 백업 + www/new → www/_disabled_new
  python3 scripts/disable_new_cafe24.py --restore   # www/_disabled_new → www/new 되돌리기

`.env` 에서 아래 값을 읽는다(두 이름 모두 지원, 앞의 이름이 우선):
  CAFE24_FTP_HOST / CAFE24_HOST            예) mydcompany.cafe24.com
  CAFE24_FTP_USER / CAFE24_USER
  CAFE24_FTP_PASS / CAFE24_PASSWORD
  CAFE24_FTP_PORT / CAFE24_PORT            생략 시 3822
  CAFE24_PROTOCOL                          sftp(기본) | ftp
  CAFE24_FTP_TLS                           1이면 FTP 대신 FTPS 먼저 시도
  CAFE24_KEY_FILE                          (선택) SFTP 키 파일 경로

SFTP(paramiko) 우선, 실패하면 FTP(ftplib)로 넘어간다.
"""
from __future__ import annotations

import datetime as dt
import ftplib
import io
import json
import os
import posixpath
import stat as stat_mod
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from run import _load_env  # noqa: E402

NEW_DIR = "new"
DISABLED = "_disabled_new"
CHECK_URLS = [
    "https://mydcompany.cafe24.com/new/",   # 카페24 임시 도메인(같은 서버의 별칭)
    "http://www.mydskin.co.kr/new/",        # 표준 도메인
]
MAX_BACKUP_BYTES = 20 * 1024 * 1024  # 파일 1개 백업 상한(넘으면 목록만 남기고 건너뜀)


# ---------------------------------------------------------------- .env 값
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
    missing = [k for k, v in (("CAFE24_FTP_HOST", host), ("CAFE24_FTP_USER", user), ("CAFE24_FTP_PASS", pw)) if not v]
    if missing:
        sys.exit(
            "`.env` 에 접속 정보가 없습니다: " + ", ".join(missing) + "\n"
            "  예) CAFE24_FTP_HOST=mydcompany.cafe24.com\n"
            "      CAFE24_FTP_USER=<카페24 FTP 아이디>\n"
            "      CAFE24_FTP_PASS=<카페24 FTP 비밀번호>\n"
            "      CAFE24_FTP_PORT=3822"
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
    """paramiko SFTP를 공통 인터페이스로 감싼다."""

    name = "SFTP"

    def __init__(self, host: str, port: int, user: str, pw: str, key_file: str | None = None) -> None:
        import paramiko

        self.ssh = paramiko.SSHClient()
        self.ssh.load_system_host_keys()
        self.ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        self.ssh.connect(host, port=port, username=user, password=pw,
                         key_filename=key_file or None, timeout=20)
        self.sftp = self.ssh.open_sftp()

    def listdir(self, path: str) -> list[str]:
        return self.sftp.listdir(path)

    def entries(self, path: str) -> list[tuple[str, bool, int]]:
        """(이름, 디렉터리 여부, 바이트 크기) — 파일마다 stat 한 번씩만."""
        out = []
        for name in self.sftp.listdir(path):
            st = self.sftp.stat(f"{path}/{name}")
            is_dir = stat_mod.S_ISDIR(st.st_mode)
            out.append((name, is_dir, 0 if is_dir else st.st_size))
        return sorted(out)

    def isdir(self, path: str) -> bool:
        try:
            return stat_mod.S_ISDIR(self.sftp.stat(path).st_mode)
        except IOError:
            return False

    def exists(self, path: str) -> bool:
        try:
            self.sftp.stat(path)
            return True
        except IOError:
            return False

    def read(self, path: str) -> bytes:
        with self.sftp.open(path, "rb") as f:
            return f.read()

    def size(self, path: str) -> int:
        return self.sftp.stat(path).st_size

    def put(self, path: str, data: bytes) -> None:
        with self.sftp.open(path, "wb") as f:
            f.write(data)

    def rename(self, src: str, dst: str) -> None:
        if hasattr(self.sftp, "posix_rename"):
            try:
                self.sftp.posix_rename(src, dst)
                return
            except IOError:
                pass
        self.sftp.rename(src, dst)

    def close(self) -> None:
        try:
            self.sftp.close()
        finally:
            self.ssh.close()


class FtpTransport:
    """ftplib(FTP/FTPS)을 같은 인터페이스로 감싼다."""

    name = "FTP"

    def __init__(self, host: str, port: int, user: str, pw: str, tls: bool = False) -> None:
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
                print(f"  FTP 접속 재시도 {attempt + 1}/2 ({exc})")
                time.sleep(2)

    def listdir(self, path: str) -> list[str]:
        try:
            return [name for name, _ in self.ftp.mlsd(path) if name not in (".", "..")]
        except (ftplib.error_perm, AttributeError):
            lines: list[str] = []
            self.ftp.retrlines(f"LIST {path}", lines.append)
            names = []
            for line in lines:
                parts = line.split(maxsplit=8)
                if len(parts) >= 9:
                    names.append(parts[8])
            return [n for n in names if n not in (".", "..")]

    def entries(self, path: str) -> list[tuple[str, bool, int]]:
        """(이름, 디렉터리 여부, 바이트 크기). MLSD 우선, 안 되면 LIST 파싱."""
        try:
            out = []
            for name, facts in self.ftp.mlsd(path):
                if name in (".", ".."):
                    continue
                is_dir = facts.get("type") == "dir"
                out.append((name, is_dir, 0 if is_dir else int(facts.get("size", 0))))
            return sorted(out)
        except (ftplib.error_perm, AttributeError):
            lines: list[str] = []
            self.ftp.retrlines(f"LIST {path}", lines.append)
            out = []
            for line in lines:
                parts = line.split(maxsplit=8)
                if len(parts) < 9 or parts[8] in (".", ".."):
                    continue
                is_dir = line.startswith("d")
                try:
                    size = 0 if is_dir else int(parts[4])
                except (IndexError, ValueError):
                    size = 0
                out.append((parts[8], is_dir, size))
            return sorted(out)

    def isdir(self, path: str) -> bool:
        try:
            cur = self.ftp.pwd()
        except ftplib.all_errors:
            cur = "/"
        try:
            self.ftp.cwd(path)
            self.ftp.cwd(cur)
            return True
        except ftplib.all_errors:
            return False

    def exists(self, path: str) -> bool:
        parent, name = posixpath.split(path)
        try:
            return name in self.listdir(parent or ".")
        except ftplib.all_errors:
            return False

    def read(self, path: str) -> bytes:
        buf = io.BytesIO()
        self.ftp.retrbinary(f"RETR {path}", buf.write)
        return buf.getvalue()

    def size(self, path: str) -> int:
        parent, name = posixpath.split(path)
        try:
            for fname, facts in self.ftp.mlsd(parent or "."):
                if fname == name:
                    return int(facts.get("size", 0))
        except ftplib.all_errors:
            pass
        return len(self.read(path)) if not self.isdir(path) else 0

    def put(self, path: str, data: bytes) -> None:
        self.ftp.storbinary(f"STOR {path}", io.BytesIO(data))

    def rename(self, src: str, dst: str) -> None:
        self.ftp.rename(src, dst)

    def close(self) -> None:
        try:
            self.ftp.quit()
        except ftplib.all_errors:
            try:
                self.ftp.close()
            except ftplib.all_errors:
                pass


def _connect(c: dict):
    tried: list[str] = []
    if c["protocol"] != "ftp":
        try:
            print(f"SFTP 접속: {c['host']}:{c['port']} ({c['user']}) ...")
            return SftpTransport(c["host"], c["port"], c["user"], c["pw"], c["key_file"])
        except Exception as exc:  # paramiko 미설치·인증 실패·타임아웃 모두 FTP로 넘어간다
            tried.append(f"SFTP({type(exc).__name__}: {exc})")
            print(f"  SFTP 접속 실패 → FTP로 재시도: {type(exc).__name__}: {exc}")
    ftp_port = 21 if c["port"] == 3822 else c["port"]
    for tls in ([True, False] if c["tls"] else [False, True]):
        try:
            print(f"{'FTPS' if tls else 'FTP'} 접속: {c['host']}:{ftp_port} ({c['user']}) ...")
            return FtpTransport(c["host"], ftp_port, c["user"], c["pw"], tls=tls)
        except Exception as exc:
            tried.append(f"{'FTPS' if tls else 'FTP'}({type(exc).__name__}: {exc})")
            print(f"  {'FTPS' if tls else 'FTP'} 접속 실패: {type(exc).__name__}: {exc}")
    sys.exit("접속하지 못했습니다:\n  " + "\n  ".join(tried) + "\n`.env` 의 호스트·포트(3822)·아이디·비밀번호를 확인하세요.")


# ---------------------------------------------------------------- 웹 루트
def _web_base(t) -> str:
    """로그인 위치가 웹 루트인지(`www/` 아래인지) 확인해 접두사를 돌려준다."""
    root = t.listdir(".")
    return "www" if "www" in root else ""


def _join(*parts: str) -> str:
    return "/".join(p.strip("/") for p in parts if p not in ("", None))


# ---------------------------------------------------------------- 백업
def _backup_tree(t, remote_dir: str, local_dir: Path) -> tuple[int, int, list[str]]:
    local_dir.mkdir(parents=True, exist_ok=True)
    files = 0
    total = 0
    skipped: list[str] = []

    def walk(remote: str, local: Path, rel: str) -> None:
        nonlocal files, total
        for name, is_dir, size in t.entries(remote):
            rpath = f"{remote}/{name}"
            lpath = local / name
            rrel = f"{rel}/{name}" if rel else name
            if is_dir:
                lpath.mkdir(parents=True, exist_ok=True)
                walk(rpath, lpath, rrel)
                continue
            try:
                if size > MAX_BACKUP_BYTES:
                    skipped.append(f"{rrel} ({size} bytes, 상한 초과)")
                    print(f"  [건너뜀] {rrel} ({size:,} bytes)")
                    continue
                data = t.read(rpath)
                lpath.write_bytes(data)
                files += 1
                total += len(data)
                print(f"  [백업] {rrel} ({len(data):,} bytes)")
            except Exception as exc:
                skipped.append(f"{rrel} ({type(exc).__name__}: {exc})")
                print(f"  [실패] {rrel}: {type(exc).__name__}: {exc}")

    walk(remote_dir, local_dir, "")
    return files, total, skipped


def _backup_dir() -> Path:
    stamp = dt.datetime.now().strftime("%Y%m%d")
    base = ROOT / "backups" / f"cafe24_new_{stamp}"
    if base.exists():
        base = ROOT / "backups" / f"cafe24_new_{stamp}_{dt.datetime.now():%H%M%S}"
    return base


# ---------------------------------------------------------------- HTTP 확인
def _http_check(urls: list[str]) -> list[dict]:
    out = []
    for url in urls:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (geo-dashboard-check)"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                body = resp.read(200)
                out.append({"url": url, "status": resp.status, "bytes": len(body)})
        except urllib.error.HTTPError as exc:
            out.append({"url": url, "status": exc.code, "bytes": 0})
        except Exception as exc:
            out.append({"url": url, "status": f"{type(exc).__name__}: {exc}", "bytes": 0})
        row = out[-1]
        mark = "차단됨" if row["status"] in (403, 404, 410) else "아직 열림"
        print(f"  {row['status']} · {row['bytes']}바이트 · {mark} — {url}")
    return out


# ---------------------------------------------------------------- 동작
def _find_disabled(t, base: str) -> list[str]:
    parent = base or "."
    names = [n for n in t.listdir(parent) if n == DISABLED or n.startswith(DISABLED + "_")]
    return sorted(names, reverse=True)  # 타임스탬프가 붙은 최신 이름이 앞


def main(argv: list[str]) -> int:
    dry = "--dry-run" in argv
    restore = "--restore" in argv
    no_backup = "--no-backup" in argv

    _load_env(ROOT / ".env")
    c = _creds()
    t = _connect(c)
    try:
        base = _web_base(t)
        parent = base or "."
        new_path = _join(base, NEW_DIR)
        print(f"웹 루트: {parent} (root 목록: {', '.join(sorted(t.listdir('.'))[:8])} ...)")

        if restore:
            src = _join(base, DISABLED)
            if not t.exists(src):
                try:
                    existing = _find_disabled(t, base)
                except Exception:
                    existing = []
                if not existing:
                    print(f"되돌릴 `{DISABLED}` 디렉터리가 없습니다.")
                    return 0
                src = _join(base, existing[0])
            dst = new_path
            if t.exists(dst):
                print(f"`{dst}` 가 이미 있어 되돌리지 않았습니다. 서버 상태를 먼저 확인하세요.")
                return 1
            t.rename(src, dst)
            print(f"되돌림: {src} → {dst}")
            print("확인:")
            _http_check(CHECK_URLS)
            return 0

        if not t.exists(new_path) or not t.isdir(new_path):
            print(f"`{new_path}` 디렉터리가 없습니다. 이미 비활성화되었거나 경로가 다릅니다.")
            for name in _find_disabled(t, base):
                print(f"  후보: {_join(base, name)}")
            print("확인:")
            _http_check(CHECK_URLS)
            return 0

        bdir = None
        if no_backup:
            print(f"\n[1/3] --no-backup: 로컬 다운로드 백업 생략 (서버에 `{_join(base, DISABLED)}` 로 그대로 보존됩니다)")
        else:
            print(f"\n[1/3] `{new_path}` 내부 목록·백업")
            names = sorted(t.listdir(new_path))
            print(f"  항목 {len(names)}개: {', '.join(names[:20])}{' …' if len(names) > 20 else ''}")
            bdir = _backup_dir()
            files, total, skipped = _backup_tree(t, new_path, bdir)
            manifest = {
                "created_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
                "remote_dir": new_path,
                "files": files,
                "bytes": total,
                "skipped": skipped,
            }
            (bdir / "_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"  백업 완료: {files}개 파일 · {total:,} bytes → {bdir.relative_to(ROOT) if bdir.is_relative_to(ROOT) else bdir}")
            if skipped:
                print(f"  건너뛴 파일 {len(skipped)}개: {', '.join(skipped[:5])}")

        if dry:
            print("\n[2/3] --dry-run 이므로 이름 변경은 하지 않습니다.")
            return 0

        print(f"\n[2/3] 이름 변경: {new_path} → {_join(base, DISABLED)}")
        target_name = DISABLED
        if t.exists(_join(base, target_name)):
            target_name = f"{DISABLED}_{dt.datetime.now():%Y%m%d_%H%M%S}"
            print(f"  `{_join(base, DISABLED)}` 가 이미 있어 `{target_name}` 로 바꿉니다.")
        t.rename(new_path, _join(base, target_name))
        print(f"  완료: {new_path} → {_join(base, target_name)}")

        print("\n[3/3] 접속 확인 (/new/ 가 막혔는지)")
        rows = _http_check(CHECK_URLS)
        ok = all(r["status"] in (403, 404, 410) for r in rows)
        print("\n" + ("비활성화 확인됨: /new/ 가 더 이상 200이 아닙니다." if ok
                      else "주의: 아직 200이 나옵니다. 서버 캐시일 수 있으니 1~2분 뒤 다시 확인하세요."))
        backup_note = f"   (백업: {bdir.name})" if bdir else "   (서버 _disabled_new에서 즉시 복구)"
        print(f"되돌리려면: python3 scripts/disable_new_cafe24.py --restore{backup_note}")
        return 0 if ok else 1
    finally:
        t.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
