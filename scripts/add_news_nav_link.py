"""스킨보톡스 사이트(`www/sinsa/`)의 메인·스킨보톡스 페이지 메뉴에 '공식 자료·소식'(news.html) 링크를 넣는다.

`news.html` 은 만들 때 그 페이지 한 장만 올렸기 때문에(`scripts/init_sinsa_news.py`), `index.html` 과
`skin-botox.html` 의 상단 메뉴·하단 '바로가기'에는 이 페이지로 가는 링크가 없다. 사이트 안에서 아무 페이지도
가리키지 않는 페이지는 방문자도 찾지 못하고, 검색·AI 크롤러도 사이트맵으로만 알 수 있다.

바꾸는 것(두 파일 각각, 이미 있으면 건드리지 않는다):
  - 상단 메뉴 `<nav id="main-navigation">` 안, '스킨보톡스' 다음에  `<a href="news.html">공식 자료·소식</a>`
  - 하단 '바로가기' 목록, '스킨보톡스' 다음에  `<li><a href="news.html">공식 자료·소식</a></li>`
`news.html` 에 이미 있는 메뉴와 같은 순서·같은 문구다. 이 두 파일 밖의 원격 파일은 읽지도 쓰지도 않는다.

사용법 (맥 터미널, 저장소 루트에서):
  python3 scripts/add_news_nav_link.py --dry-run   # 내려받아 바뀔 부분만 확인 (백업·업로드 안 함)
  python3 scripts/add_news_nav_link.py             # 백업 → 업로드 → 라이브 페이지 확인
  python3 scripts/add_news_nav_link.py --verify    # 접속 없이 라이브 페이지만 확인
  python3 scripts/add_news_nav_link.py --restore   # 가장 최근 백업 원본으로 되돌리기

원본은 `backups/cafe24_news_nav_YYYYMMDD/<파일명>` 에 바이트 그대로 남는다. 접속 값(.env)과 전송 방식은
`scripts/fix_myd03_redirect.py`·`scripts/fix_sinsa_brand_links.py` 의 것을 그대로 쓴다.
"""
from __future__ import annotations

import argparse
import datetime as dt
import re
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

FILES = ("index.html", "skin-botox.html")
LIVE_BASE = "http://www.mydskin.co.kr/sinsa/"
LABEL = "공식 자료·소식"
BACKUP_PREFIX = "cafe24_news_nav_"

_NAV = re.compile(rb'<nav\b[^>]*\bid="main-navigation"[^>]*>.*?</nav>', re.S | re.I)
_FOOTER = re.compile(rb"<footer\b.*?</footer>", re.S | re.I)
_NAV_BOTOX = re.compile(rb'<a\b[^>]*\bhref="skin-botox\.html"[^>]*>[^<]*</a>', re.I)
_FOOT_BOTOX = re.compile(rb'<li>\s*<a\b[^>]*\bhref="skin-botox\.html"[^>]*>[^<]*</a>\s*</li>', re.I)
_HAS_NEWS = re.compile(rb'href="news\.html"', re.I)


def _encoding(data: bytes) -> str:
    """페이지의 문자 인코딩(메타 태그 기준). 넣는 한글 문구를 같은 인코딩으로 맞추기 위해 쓴다."""
    m = re.search(rb"charset\s*=\s*[\"']?([\w-]+)", data[:4096], re.I)
    name = m.group(1).decode("ascii", "ignore").lower() if m else "utf-8"
    return "cp949" if name in ("euc-kr", "cp949", "ks_c_5601-1987") else "utf-8"


def _insert_after(block: bytes, anchor: re.Pattern, addition: bytes) -> tuple[bytes, bool]:
    """`block` 안에 news.html 링크가 없을 때만, `anchor` 로 찾은 '스킨보톡스' 항목 바로 뒤에 `addition` 을 넣는다."""
    if _HAS_NEWS.search(block):
        return block, False
    m = anchor.search(block)
    if not m:
        return block, False
    return block[:m.end()] + addition + block[m.end():], True


def rewrite(data: bytes) -> tuple[bytes, list[str]]:
    """(바뀐 내용, 바꾼 곳 이름 목록). 상단 메뉴와 하단 바로가기만 건드리고, 나머지 바이트는 그대로 둔다."""
    label = LABEL.encode(_encoding(data))
    done: list[str] = []
    nav = _NAV.search(data)
    if nav:
        new_nav, ok = _insert_after(nav.group(0), _NAV_BOTOX, b'\n<a href="news.html">' + label + b"</a>")
        if ok:
            data = data[:nav.start()] + new_nav + data[nav.end():]
            done.append("상단 메뉴")
    foot = _FOOTER.search(data)
    if foot:
        new_foot, ok = _insert_after(foot.group(0), _FOOT_BOTOX, b'<li><a href="news.html">' + label + b"</a></li>")
        if ok:
            data = data[:foot.start()] + new_foot + data[foot.end():]
            done.append("하단 바로가기")
    return data, done


def has_links(data: bytes) -> tuple[bool, bool]:
    """(상단 메뉴에 news.html 링크가 있는가, 하단에 있는가)."""
    nav, foot = _NAV.search(data), _FOOTER.search(data)
    return (bool(nav and _HAS_NEWS.search(nav.group(0))), bool(foot and _HAS_NEWS.search(foot.group(0))))


def _backup_dir() -> Path:
    base = ROOT / "backups" / f"{BACKUP_PREFIX}{dt.datetime.now():%Y%m%d}"
    return base if not base.exists() else ROOT / "backups" / f"{BACKUP_PREFIX}{dt.datetime.now():%Y%m%d_%H%M%S}"


def _latest_backup() -> Path | None:
    found = sorted(p for p in (ROOT / "backups").glob(f"{BACKUP_PREFIX}*") if any((p / f).is_file() for f in FILES)) \
        if (ROOT / "backups").exists() else []
    return found[-1] if found else None


def verify() -> bool:
    """라이브 페이지를 열어 두 파일 모두 상단·하단에 링크가 있는지 본다."""
    ok = True
    for name in FILES:
        try:
            req = urllib.request.Request(LIVE_BASE + name, headers={"User-Agent": "Mozilla/5.0 (geo-news-nav)"})
            with urllib.request.urlopen(req, timeout=15) as r:
                top, bottom = has_links(r.read())
        except Exception as exc:  # noqa: BLE001
            print(f"  [확인 실패] {LIVE_BASE}{name} — {type(exc).__name__}")
            ok = False
            continue
        print(f"  {LIVE_BASE}{name} — 상단 메뉴 {'있음' if top else '없음'} · 하단 바로가기 {'있음' if bottom else '없음'}")
        ok = ok and top and bottom
    return ok


def run_apply(dry_run: bool) -> int:
    from fix_myd03_redirect import _connect, _creds, _load_env, _upload, sha256
    from fix_sinsa_brand_links import _fetch, _looks_like_html, _preview

    _load_env(ROOT / ".env")
    print("[1/4] 접속 · 원본 내려받기")
    t = _connect(_creds())
    try:
        plan = []
        for name in FILES:
            remote, original = _fetch(t, name)
            print(f"  ({t.name}) {remote} · {len(original):,} bytes · sha256 {sha256(original)}")
            if not _looks_like_html(original):
                print(f"  중단: {remote} 가 HTML 로 보이지 않습니다. 미리보기: {_preview(original)}")
                return 1
            new, done = rewrite(original)
            plan.append((name, remote, original, new, done))

        changed = [p for p in plan if p[4]]
        print(f"\n[2/4] 바뀔 부분 — {len(changed)}개 파일")
        for name, remote, original, new, done in plan:
            top, bottom = has_links(original)
            if done:
                print(f"  · {remote}: {', '.join(done)}에 '{LABEL}' 링크 추가 (+{len(new) - len(original)} bytes)")
            elif top and bottom:
                print(f"  · {remote}: 이미 링크가 있어 바꾸지 않음")
            else:
                print(f"  · {remote}: 메뉴에서 '스킨보톡스' 항목을 찾지 못해 바꾸지 않음 — 직접 확인이 필요합니다")
        if not changed:
            print("\n[3/4] 바꿀 파일이 없어 업로드하지 않습니다.")
            return 0
        if dry_run:
            print("\n[3/4] --dry-run: 백업·업로드를 하지 않았습니다.")
            return 0

        bdir = _backup_dir()
        bdir.mkdir(parents=True, exist_ok=True)
        for name, remote, original, new, done in changed:
            (bdir / name).write_bytes(original)
            (bdir / f"{name}.remote").write_text(remote, encoding="utf-8")
        print(f"\n[3/4] 원본 백업 → {bdir.relative_to(ROOT)} (바이트 그대로)")
        for name, remote, original, new, done in changed:
            print(f"  업로드: {remote} · {len(new):,} bytes")
            if not _upload(t, remote, new):
                print(f"  {name} 업로드 결과가 올린 내용과 다릅니다. `--restore` 로 되돌릴 수 있습니다.")
                return 1
            print("  [OK] 업로드 후 다시 읽은 내용 일치")
    finally:
        t.close()
    print("\n[4/4] 라이브 페이지 확인")
    ok = verify()
    print(f"\n되돌리기: python3 scripts/add_news_nav_link.py --restore")
    return 0 if ok else 1


def run_restore() -> int:
    from fix_myd03_redirect import _connect, _creds, _load_env, _upload

    bdir = _latest_backup()
    if not bdir:
        print(f"복원할 백업이 없습니다: backups/{BACKUP_PREFIX}*/")
        return 1
    _load_env(ROOT / ".env")
    t = _connect(_creds())
    try:
        for name in FILES:
            src, where = bdir / name, bdir / f"{name}.remote"
            if not (src.is_file() and where.is_file()):
                continue
            remote = where.read_text(encoding="utf-8").strip()
            print(f"  복원: {remote} ← {src.relative_to(ROOT)}")
            if not _upload(t, remote, src.read_bytes()):
                return 1
    finally:
        t.close()
    return 0


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="스킨보톡스 사이트 메뉴에 '공식 자료·소식' 링크 추가")
    ap.add_argument("--dry-run", action="store_true", help="내려받아 바뀔 부분만 확인(백업·업로드 안 함)")
    ap.add_argument("--verify", action="store_true", help="접속 없이 라이브 페이지만 확인")
    ap.add_argument("--restore", action="store_true", help="가장 최근 백업으로 되돌리기")
    args = ap.parse_args(argv)
    if args.verify:
        return 0 if verify() else 1
    if args.restore:
        return run_restore()
    return run_apply(dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
