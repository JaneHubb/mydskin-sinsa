"""모바일 신사점 `www/m/sub_01_02_01.php` → `http://www.mydskin.co.kr/sinsa/` 301 리다이렉트

모바일 사이트의 신사점(지점별 소개) 페이지 `sub_01_02_01.php` 를 새 반응형 신사점 페이지
`http://www.mydskin.co.kr/sinsa/` 로 **301 리다이렉트**시키는 스크립트다.
`http://m.mydskin.co.kr/sub_01_02_01.php` 와 `http://www.mydskin.co.kr/m/sub_01_02_01.php`
는 같은 파일(서버 기준 `www/m/sub_01_02_01.php`)이라 한 번만 바꾸면 둘 다 바뀐다.

양재점(`sub_01_02_02.php`) 등 다른 파일은 읽지도 쓰지도 않는다(목록 조회도 하지 않는다).

사용법 (맥 터미널, 저장소 루트에서):
  python3 scripts/fix_mobile_sinsa_redirect.py --dry-run   # 내려받아 결과만 확인 (백업·업로드 안 함)
  python3 scripts/fix_mobile_sinsa_redirect.py             # 백업 → 업로드 → 라이브 301 검증
  python3 scripts/fix_mobile_sinsa_redirect.py --verify    # 접속 없이 라이브 301·Location 만 확인
  python3 scripts/fix_mobile_sinsa_redirect.py --restore   # 가장 최근 백업 원본으로 되돌리기
  python3 scripts/fix_mobile_sinsa_redirect.py --force     # PHP 파일로 보이지 않아도 강제 업로드

원본은 `backups/cafe24_mobile_sinsa_YYYYMMDD/sub_01_02_01.php` 에 **바이트 그대로** 남는다
(같은 날 다시 실행해 폴더가 이미 있으면 `cafe24_mobile_sinsa_YYYYMMDD_HHMMSS` 로 새로 만든다).

`.env` 접속 값(CAFE24_HOST·CAFE24_USER·CAFE24_PASSWORD·CAFE24_PORT, `CAFE24_FTP_*` 이름도 허용)과
SFTP 우선 + FTP 폴백(포트 3822) 방식은 `scripts/fix_myd03_redirect.py` 의 것을 그대로 쓴다
(전송 계층·백업 규칙·`_upload` 재읽기 확인을 그대로 import 해 쓴다).
paramiko 가 없으면 FTP 로 자동 전환한다.
"""
from __future__ import annotations

import argparse
import datetime as dt
import http.client
import json
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from fix_myd03_redirect import (  # noqa: E402  (접속·전송 계층은 기존 스크립트와 동일하게)
    MAX_BYTES,
    _connect,
    _creds,
    _load_env,
    _upload,
    sha256,
)

# 원격 경로(로그인 위치 기준). 브리프는 앞의 경로이며, 없을 때만 뒤를 시도한다.
REMOTE_PRIMARY = "www/m/sub_01_02_01.php"
REMOTE_FALLBACK = "m/sub_01_02_01.php"

# 업로드할 내용(브리프 지정). 파일 맨 앞이 `<?php` 여야 301 헤더가 나간다.
TARGET = "http://www.mydskin.co.kr/sinsa/"
REDIRECT_BODY = (
    "<?php\n"
    f"header('Location: {TARGET}', true, 301);\n"
    "exit;\n"
).encode("utf-8")

# 라이브 확인: 리다이렉트를 따라가지 않고 301 헤더만 본다.
CHECK_HOST = "m.mydskin.co.kr"
CHECK_PATH = "/sub_01_02_01.php"
# 같은 파일을 서버의 다른 주소로도 한 번 더 확인한다(참고용, 실패해도 치명적이지 않음).
CHECK_HOST_ALT = "www.mydskin.co.kr"
CHECK_PATH_ALT = "/m/sub_01_02_01.php"

LIVE_BYTES_REFERENCE = 2884          # 2026-11-25 두 주소 모두 2,884B(렌더링 결과) 확인
UA = "Mozilla/5.0 (geo-mobile-sinsa-redirect)"


# ---------------------------------------------------------------- 백업
def _backup_dir() -> Path:
    base = ROOT / "backups" / f"cafe24_mobile_sinsa_{dt.datetime.now():%Y%m%d}"
    if base.exists():
        base = ROOT / "backups" / f"cafe24_mobile_sinsa_{dt.datetime.now():%Y%m%d_%H%M%S}"
    return base


def _latest_backup() -> Path | None:
    root = ROOT / "backups"
    if not root.exists():
        return None
    found = sorted(
        (p for p in root.glob("cafe24_mobile_sinsa_*") if (p / "sub_01_02_01.php").is_file()),
        key=lambda p: p.name,
    )
    return found[-1] if found else None


# ---------------------------------------------------------------- 라이브 확인
def _target_ok(location: str, expected: str) -> bool:
    got, want = urlsplit(location.strip()), urlsplit(expected)
    return (got.scheme.lower() == want.scheme.lower()
            and got.netloc.lower() == want.netloc.lower()
            and got.path == want.path
            and not got.query and not got.fragment)


def _request_once(host: str, path: str) -> tuple[object, str, str]:
    conn = http.client.HTTPConnection(host, 80, timeout=20)
    try:
        conn.request("GET", path, headers={"User-Agent": UA,
                                           "Cache-Control": "no-cache, no-store",
                                           "Pragma": "no-cache"})
        resp = conn.getresponse()
        status = resp.status
        location = (resp.getheader("Location") or "").strip()
        head = resp.read(200).decode("utf-8", "replace").strip().replace("\n", " ")
        return status, location, head
    except Exception as exc:  # noqa: BLE001
        return f"{type(exc).__name__}: {exc}", "", ""
    finally:
        conn.close()


def _check_redirect(host: str, path: str, tries: int = 3, delay: float = 3.0) -> bool:
    """리다이렉트를 따라가지 않고 301 · Location 만 확인한다."""
    print(f"\n  GET http://{host}{path}")
    status, location, head = "", "", ""
    for i in range(tries):
        url_path = path if i == 0 else f"{path}?_={int(time.time())}"
        status, location, head = _request_once(host, url_path)
        if status == 301 and _target_ok(location, TARGET):
            print(f"  [OK] {status} · Location: {location}")
            return True
        if i < tries - 1:
            time.sleep(delay)          # 업로드 직후 캐시·반영 지연 대비
    print(f"  [NG] {status} · Location: {location or '(없음)'}")
    print(f"       기대값: 301 · Location: {TARGET}")
    if status == 200 and "<?php" in head:
        print("       본문에 `<?php` 가 그대로 보입니다 — 이 폴더에서 PHP 가 실행되지 않았을 수 있습니다.")
        print("       바로 `--restore` 로 되돌리세요.")
    elif status == 200:
        print("       아직 옛 페이지가 200 으로 나옵니다. 1~2분 뒤 `--verify` 로 다시 확인하세요.")
    return False


def http_check(tries: int = 3, delay: float = 3.0) -> bool:
    print("\n[4/4] 라이브 검증 (리다이렉트 미추적)")
    ok = _check_redirect(CHECK_HOST, CHECK_PATH, tries=tries, delay=delay)
    print(f"\n  참고: http://{CHECK_HOST_ALT}{CHECK_PATH_ALT} (같은 파일)")
    alt_ok = _check_redirect(CHECK_HOST_ALT, CHECK_PATH_ALT, tries=1)
    if not alt_ok:
        print("       위 주소는 다르게 나올 수 있습니다(주 서버 설정에 따라). 본 검증은 위 결과를 따릅니다.")
    return ok


def _check_restored(tries: int = 2, delay: float = 2.0) -> bool:
    """복원 확인: 301 이 아니고 본문이 옛 페이지(200)로 돌아왔는지."""
    print("\n[복원 확인] 리다이렉트가 사라졌는지 확인")
    status, location, _head = "", "", ""
    for i in range(tries):
        url_path = CHECK_PATH if i == 0 else f"{CHECK_PATH}?_={int(time.time())}"
        status, location, _head = _request_once(CHECK_HOST, url_path)
        if status == 200:
            print(f"  [OK] {status} · 옛 모바일 페이지로 돌아왔습니다.")
            return True
        time.sleep(delay)
    print(f"  [NG] {status} · Location: {location or '(없음)'} (200 이어야 합니다)")
    return False


# ---------------------------------------------------------------- 가드
def _looks_like_php(data: bytes) -> bool:
    head = data[:1024]
    return b"<" in head and (b"<?php" in data[:4096] or b"<?include" in data[:4096]
                             or b"<? include" in data[:4096] or b"<html" in head.lower()
                             or b"<!doctype" in head.lower())


def _already_redirect(data: bytes) -> bool:
    """이미 같은 301 리다이렉트로 바뀐 파일인지(공백 차이는 무시)."""
    if data.strip() == REDIRECT_BODY.strip():
        return True
    return len(data) < 500 and TARGET.encode() in data and b"301" in data and b"Location" in data


def _preview(data: bytes, width: int = 200) -> str:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        text = data.decode("euc-kr", "replace")
    flat = " ".join(text.split())
    return flat if len(flat) <= width else flat[:width] + "…"


# ---------------------------------------------------------------- 원격 읽기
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


# ---------------------------------------------------------------- 동작
def run_apply(dry_run: bool, force: bool) -> int:
    _load_env(ROOT / ".env")
    print("[1/4] 접속 · 원본 내려받기")
    bdir: Path | None = None
    t = _connect(_creds())
    try:
        remote, original = _fetch_original(t)
        print(f"  ({t.name}) {remote} · {len(original):,} bytes · sha256 {sha256(original)}")
        print(f"  참고: 라이브 렌더링 결과는 {LIVE_BYTES_REFERENCE:,}B 였습니다(원본 PHP 파일 크기는 다를 수 있음).")

        if _already_redirect(original):
            print("  이미 http://www.mydskin.co.kr/sinsa/ 301 리다이렉트입니다. 업로드하지 않습니다.")
            return 0 if http_check() else 1

        if not _looks_like_php(original) and not force:
            print("  내려받은 내용이 PHP/HTML 로 보이지 않아 중단합니다(엉뚱한 파일 덮어쓰기 방지).")
            print(f"    미리보기: {_preview(original)}")
            print("    그래도 이 파일이 맞으면 `--force` 로 다시 실행하세요.")
            return 1

        print("\n[2/4] 바뀔 내용")
        print(f"    - 지금: {_preview(original, 140)}")
        for line in REDIRECT_BODY.decode("utf-8").rstrip("\n").splitlines():
            print(f"    + {line}")

        if dry_run:
            print("\n[3/4] --dry-run: 백업·업로드를 하지 않았습니다.")
            print("[4/4] 건너뜀 (라이브 확인은 --verify)")
            return 0

        bdir = _backup_dir()
        bdir.mkdir(parents=True, exist_ok=True)
        (bdir / "sub_01_02_01.php").write_bytes(original)     # 원본 바이트 그대로
        (bdir / "_manifest.json").write_text(json.dumps({
            "created_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "remote": remote,
            "transport": t.name,
            "bytes_before": len(original),
            "sha256_before": sha256(original),
            "bytes_after": len(REDIRECT_BODY),
            "sha256_after": sha256(REDIRECT_BODY),
            "target": TARGET,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n[3/4] 원본 백업 → {bdir.relative_to(ROOT)} (sub_01_02_01.php, 바이트 그대로)")

        print(f"  업로드: {remote} · {len(REDIRECT_BODY)} bytes · sha256 {sha256(REDIRECT_BODY)}")
        if not _upload(t, remote, REDIRECT_BODY):
            print("  업로드 결과가 올린 내용과 다릅니다. 백업 폴더에서 --restore 로 되돌릴 수 있습니다.")
            return 1
        print("  [OK] 업로드 후 다시 읽은 내용 일치")
    finally:
        t.close()

    ok = http_check()
    if bdir is not None:
        print(f"\n백업: {bdir.relative_to(ROOT)}  (되돌리기: python3 scripts/fix_mobile_sinsa_redirect.py --restore)")
    return 0 if ok else 1


def run_restore() -> int:
    bdir = _latest_backup()
    if bdir is None:
        print("복원할 백업이 없습니다: backups/cafe24_mobile_sinsa_*/sub_01_02_01.php")
        return 1
    data = (bdir / "sub_01_02_01.php").read_bytes()
    print(f"복원 원본: {bdir.relative_to(ROOT)}/sub_01_02_01.php · {len(data):,} bytes · sha256 {sha256(data)}")

    _load_env(ROOT / ".env")
    t = _connect(_creds())
    try:
        remote, current = _fetch_original(t)
        print(f"  현재 원격({t.name}): {remote} · {len(current):,} bytes · sha256 {sha256(current)}")
        if current == data:
            print("  이미 백업 원본과 같습니다. 업로드하지 않습니다.")
            return 0 if _check_restored() else 1
        if not _upload(t, remote, data):
            print("  복원 업로드 결과가 다릅니다.")
            return 1
        print("  [OK] 백업 원본으로 되돌렸습니다.")
    finally:
        t.close()
    return 0 if _check_restored() else 1


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(
        description="모바일 신사점 www/m/sub_01_02_01.php 를 http://www.mydskin.co.kr/sinsa/ 로 301 리다이렉트")
    ap.add_argument("--dry-run", action="store_true", help="내려받아 결과만 확인(백업·업로드 안 함)")
    ap.add_argument("--verify", action="store_true", help="접속 없이 라이브 301·Location 만 확인")
    ap.add_argument("--restore", action="store_true", help="가장 최근 백업 원본으로 되돌리기")
    ap.add_argument("--force", action="store_true", help="PHP/HTML 로 보이지 않아도 업로드")
    args = ap.parse_args(argv)

    if args.verify:
        return 0 if http_check() else 1
    if args.restore:
        return run_restore()
    return run_apply(dry_run=args.dry_run, force=args.force)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
