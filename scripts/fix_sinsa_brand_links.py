"""카페24 신사점 페이지의 로고·푸터 로고 링크를 `http://www.mydskin.co.kr/sinsa/` 로 통일

`www/sinsa/` 아래 3개 페이지의
  - 왼쪽 상단 로고  `<a ... class="brand" ... href="index.html">`
  - 맨 아래 왼쪽 푸터 로고 `<a ... class="brand myd-footer-brand" ... href="index.html">`
의 `href` 만 `http://www.mydskin.co.kr/sinsa/` 로 바꾼다.
이 3개 파일 밖의 원격 파일은 읽지도 쓰지도 않는다(목록 조회도 하지 않는다).

대상: `www/sinsa/index.html`, `www/sinsa/skin-botox.html`, `www/sinsa/news.html`
      (로그인 위치 기준 경로가 다르면 `sinsa/...` 로 한 번 더 시도한다)

사용법 (맥 터미널, 저장소 루트에서):
  python3 scripts/fix_sinsa_brand_links.py --dry-run   # 내려받아 바뀔 부분만 확인 (백업·업로드 안 함)
  python3 scripts/fix_sinsa_brand_links.py             # 백업 → 업로드 → 라이브 링크 검증
  python3 scripts/fix_sinsa_brand_links.py --verify    # 접속 없이 라이브 페이지만 확인
  python3 scripts/fix_sinsa_brand_links.py --restore   # 가장 최근 백업 원본으로 되돌리기

원본은 `backups/cafe24_sinsa_brand_YYYYMMDD/<파일명>` 에 **바이트 그대로** 남는다
(같은 날 다시 실행해 폴더가 이미 있으면 `cafe24_sinsa_brand_YYYYMMDD_HHMMSS` 로 새로 만든다).
치환은 문자열이 아니라 바이트(`b"…"`) 단위로 하므로 파일 인코딩을 건드리지 않는다.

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
import re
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

# 원격 경로(로그인 위치 기준). 브리프는 `www/sinsa/…` 이며, 없을 때만 `sinsa/…` 를 시도한다.
FILES = ("index.html", "skin-botox.html", "news.html")
REMOTE_DIR_PRIMARY = "www/sinsa"
REMOTE_DIR_FALLBACK = "sinsa"

TARGET = "http://www.mydskin.co.kr/sinsa/"
LIVE_BASE = "http://www.mydskin.co.kr/sinsa/"

UA = "Mozilla/5.0 (geo-sinsa-brand-links)"

# <a …> 태그 하나를 잡는다(속성 순서 무관). 그 안에서 class="brand…" 와 href 만 본다.
ANCHOR_RE = re.compile(rb"<a\b[^>]*>")
HREF_RE = re.compile(rb"""href=(["'])index\.html\1""")
BRAND_CLASS_RE = re.compile(rb"""class=(["'])brand(?: myd-footer-brand)?\1""")


# ---------------------------------------------------------------- 치환
def rewrite(data: bytes) -> tuple[bytes, int]:
    """로고·푸터 로고 `<a>` 의 href="index.html" 만 TARGET 으로 바꾼다. (바뀐 바이트, 치환 수)"""
    out: list[bytes] = []
    last = 0
    count = 0
    for m in ANCHOR_RE.finditer(data):
        tag = m.group(0)
        if not BRAND_CLASS_RE.search(tag) or not HREF_RE.search(tag):
            continue
        new_tag = HREF_RE.sub(f'href="{TARGET}"'.encode(), tag)
        out.append(data[last:m.start()])
        out.append(new_tag)
        last = m.end()
        count += 1
    out.append(data[last:])
    return b"".join(out), count


def brand_hrefs(data: bytes) -> list[str]:
    """로고·푸터 로고 `<a>` 들의 href 목록(라이브 확인용)."""
    href = re.compile(rb"""href=(["'])(.*?)\1""")
    found: list[str] = []
    for m in ANCHOR_RE.finditer(data):
        tag = m.group(0)
        if BRAND_CLASS_RE.search(tag):
            h = href.search(tag)
            found.append(h.group(2).decode("utf-8", "replace") if h else "")
    return found


def _preview(chunk: bytes, width: int = 160) -> str:
    try:
        text = chunk.decode("utf-8")
    except UnicodeDecodeError:
        text = chunk.decode("euc-kr", "replace")
    flat = " ".join(text.split())
    return flat if len(flat) <= width else flat[:width] + "…"


def _looks_like_html(data: bytes) -> bool:
    head = data[:2048].lower()
    return b"<html" in head or b"<!doctype" in head or b"<head" in head


def change_windows(original: bytes, width: int = 90) -> list[tuple[str, str]]:
    """(전, 후) 문맥 쌍 — 로고 `<a>` 태그 단위로 보여준다."""
    pairs: list[tuple[str, str]] = []
    for m in ANCHOR_RE.finditer(original):
        tag = m.group(0)
        if not BRAND_CLASS_RE.search(tag) or not HREF_RE.search(tag):
            continue
        pairs.append((_preview(tag, width), _preview(HREF_RE.sub(f'href="{TARGET}"'.encode(), tag), width)))
    return pairs


# ---------------------------------------------------------------- 백업
def _backup_dir() -> Path:
    base = ROOT / "backups" / f"cafe24_sinsa_brand_{dt.datetime.now():%Y%m%d}"
    if base.exists():
        base = ROOT / "backups" / f"cafe24_sinsa_brand_{dt.datetime.now():%Y%m%d_%H%M%S}"
    return base


def _latest_backup() -> Path | None:
    root = ROOT / "backups"
    if not root.exists():
        return None
    found = sorted((p for p in root.glob("cafe24_sinsa_brand_*") if any((p / f).is_file() for f in FILES)),
                   key=lambda p: p.name)
    return found[-1] if found else None


# ---------------------------------------------------------------- 라이브 확인
def _get(path: str) -> tuple[int, bytes]:
    conn = http.client.HTTPConnection("www.mydskin.co.kr", 80, timeout=25)
    try:
        conn.request("GET", path, headers={"User-Agent": UA,
                                           "Cache-Control": "no-cache, no-store",
                                           "Pragma": "no-cache"})
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


def _file_ok(body: bytes) -> tuple[bool, str]:
    hrefs = brand_hrefs(body)
    if not hrefs:
        return False, "로고 링크를 찾지 못했습니다"
    bad = [h for h in hrefs if not _same_target(h)]
    if bad:
        return False, f"로고 링크 {len(bad)}곳이 아직 다릅니다: {bad[:3]}"
    return True, f"로고 링크 {len(hrefs)}곳 모두 {TARGET}"


def _same_target(href: str) -> bool:
    got, want = urlsplit(href.strip()), urlsplit(TARGET)
    return (got.scheme.lower() == want.scheme.lower() and got.netloc.lower() == want.netloc.lower()
            and got.path == want.path and not got.query and not got.fragment)


def http_check(tries: int = 3, delay: float = 3.0) -> bool:
    print("\n[4/4] 라이브 확인 (http://www.mydskin.co.kr/sinsa/)")
    all_ok = True
    for name in FILES:
        ok = False
        detail = ""
        for i in range(tries):
            path = f"/sinsa/{name}" + (f"?_={int(time.time())}" if i else "")
            try:
                status, body = _get(path)
            except Exception as exc:  # noqa: BLE001
                status, body = f"{type(exc).__name__}: {exc}", b""
            if status == 200:
                ok, detail = _file_ok(body)
                if ok:
                    break
            else:
                detail = f"HTTP {status}"
            if i < tries - 1:
                time.sleep(delay)          # 업로드 직후 캐시·반영 지연 대비
        print(f"  [{'OK' if ok else 'NG'}] {name}: {detail}")
        all_ok = all_ok and ok
    return all_ok


# ---------------------------------------------------------------- 원격 읽기
def _remote_paths(name: str) -> list[str]:
    import os
    primary = (os.environ.get("CAFE24_REMOTE_DIR") or REMOTE_DIR_PRIMARY).strip("/")
    dirs = list(dict.fromkeys([primary, REMOTE_DIR_FALLBACK]))       # 순서 유지·중복 제거
    return [f"{d}/{name}" for d in dirs]


def _fetch(t, name: str) -> tuple[str, bytes]:
    errors: list[str] = []
    for remote in _remote_paths(name):
        try:
            data = t.read(remote)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{remote} ({type(exc).__name__})")
            continue
        if len(data) > MAX_BYTES:
            sys.exit(f"{remote} 가 {len(data):,} bytes 로 예상보다 큽니다. 손대지 않습니다.")
        return remote, data
    sys.exit(f"원격 파일을 읽지 못했습니다({name}): " + " / ".join(errors))


# ---------------------------------------------------------------- 동작
def run_apply(dry_run: bool) -> int:
    _load_env(ROOT / ".env")
    print("[1/4] 접속 · 원본 내려받기")
    t = _connect(_creds())
    plan: list[tuple[str, str, bytes, bytes, int]] = []      # (name, remote, original, new, count)
    try:
        for name in FILES:
            remote, original = _fetch(t, name)
            print(f"  ({t.name}) {remote} · {len(original):,} bytes · sha256 {sha256(original)}")
            if not _looks_like_html(original):
                print(f"  중단: {remote} 가 HTML 로 보이지 않습니다. 미리보기: {_preview(original)}")
                return 1
            new, count = rewrite(original)
            if count == 0:
                already = all(_same_target(h) for h in brand_hrefs(original)) and brand_hrefs(original)
                print(f"  바꿀 로고 링크 없음" + (" (이미 모두 통일됨)" if already else f" · 현재 href: {brand_hrefs(original)}"))
            plan.append((name, remote, original, new, count))

        changed = [p for p in plan if p[4]]
        print(f"\n[2/4] 바뀔 부분 — {len(changed)}개 파일 {sum(p[4] for p in plan)}곳")
        for name, remote, original, new, count in changed:
            print(f"  · {remote} ({count}곳)")
            for before, after in change_windows(original):
                print(f"    - {before}")
                print(f"    + {after}")

        if not changed:
            print("\n[3/4] 바꿀 파일이 없어 업로드하지 않습니다.")
            return 0 if http_check() else 1

        if dry_run:
            print("\n[3/4] --dry-run: 백업·업로드를 하지 않았습니다.")
            print("[4/4] 건너뜀 (라이브 확인은 --verify)")
            return 0

        bdir = _backup_dir()
        bdir.mkdir(parents=True, exist_ok=True)
        manifest = {"created_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
                    "transport": t.name, "target": TARGET, "files": {}}
        for name, remote, original, new, count in changed:
            (bdir / name).write_bytes(original)               # 원본 바이트 그대로
            manifest["files"][name] = {"remote": remote, "bytes_before": len(original),
                                       "sha256_before": sha256(original),
                                       "bytes_after": len(new), "sha256_after": sha256(new),
                                       "replaced": count}
        (bdir / "_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                                             encoding="utf-8")
        print(f"\n[3/4] 원본 백업 → {bdir.relative_to(ROOT)} (바이트 그대로)")

        for name, remote, original, new, count in changed:
            print(f"  업로드: {remote} · {len(new):,} bytes · sha256 {sha256(new)}")
            if not _upload(t, remote, new):
                print(f"  {name} 업로드 결과가 올린 내용과 다릅니다. `--restore` 로 되돌릴 수 있습니다.")
                return 1
            print("  [OK] 업로드 후 다시 읽은 내용 일치")
    finally:
        t.close()

    ok = http_check()
    print(f"\n백업: {bdir.relative_to(ROOT)}  (되돌리기: python3 scripts/fix_sinsa_brand_links.py --restore)")
    return 0 if ok else 1


def run_restore() -> int:
    bdir = _latest_backup()
    if bdir is None:
        print("복원할 백업이 없습니다: backups/cafe24_sinsa_brand_*/{index,skin-botox,news}.html")
        return 1
    _load_env(ROOT / ".env")
    t = _connect(_creds())
    try:
        for name in FILES:
            src = bdir / name
            if not src.is_file():
                print(f"  {name}: 이 백업에 없어 건너뜁니다.")
                continue
            data = src.read_bytes()
            remote, current = _fetch(t, name)
            print(f"  {name}: 백업 {bdir.name} · {len(data):,} bytes · 원격 {len(current):,} bytes")
            if current == data:
                print("    이미 백업 원본과 같습니다. 업로드하지 않습니다.")
                continue
            if not _upload(t, remote, data):
                print(f"    {name} 복원 업로드 결과가 다릅니다.")
                return 1
            print(f"    [OK] {remote} 를 백업 원본으로 되돌렸습니다.")
    finally:
        t.close()
    print("\n복원 후에는 로고 링크가 `index.html` 로 돌아갑니다(원래 상태).")
    return 0


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(
        description="카페24 신사점 index·skin-botox·news 의 로고/푸터 로고 링크를 http://www.mydskin.co.kr/sinsa/ 로 통일")
    ap.add_argument("--dry-run", action="store_true", help="내려받아 바뀔 부분만 확인(백업·업로드 안 함)")
    ap.add_argument("--verify", action="store_true", help="접속 없이 라이브 링크만 확인")
    ap.add_argument("--restore", action="store_true", help="가장 최근 백업 원본으로 되돌리기")
    args = ap.parse_args(argv)

    if args.verify:
        return 0 if http_check() else 1
    if args.restore:
        return run_restore()
    return run_apply(dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
