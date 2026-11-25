"""re2omyd.com 소스 레포(`re2omyd-admin/webroot`)의 로고·푸터 로고와 남은 신사점 링크 통일

`re2omyd.com`(GitHub Pages)의 모든 페이지에서
  - 왼쪽 상단 로고  `<a class="brand" href="/">`
  - 맨 아래 왼쪽 푸터 로고 `<a class="brand brand-footer" href="/">`
의 href 를 `http://www.mydskin.co.kr/sinsa/` 로 바꾸고,
남아 있는 `https://mydcompany.cafe24.com/sinsa/`(sameAs·social-card·푸터 홈페이지 링크)도 같은 주소로 바꾼다.

푸시는 `.env` 의 `GITHUB_TOKEN`(re2omyd-admin/webroot contents 쓰기 권한)으로 한다.
레포 사본은 `weekly` 자동화가 쓰는 `workdir/re2omyd-admin__webroot` 를 그대로 쓴다(없으면 클론).

사용법 (맥 터미널, 저장소 루트에서):
  python3 scripts/fix_re2omyd_brand_links.py --dry-run   # 최신화 후 바뀔 파일만 확인 (커밋·푸시 안 함)
  python3 scripts/fix_re2omyd_brand_links.py             # 최신화 → 커밋 → main 머지·푸시 → 라이브 확인
  python3 scripts/fix_re2omyd_brand_links.py --verify    # 레포 접속 없이 라이브 HTML 만 확인

커밋은 `geo-bot` 이름으로 남고(자동화 커밋과 동일), 변경이 없으면 아무것도 하지 않는다.
"""
from __future__ import annotations

import argparse
import http.client
import re
import ssl
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts")); sys.path.insert(0, str(ROOT))

from fix_myd03_redirect import _load_env  # noqa: E402  (.env 규칙 동일)

from deploy.git_repo import GitError, GitRepo  # noqa: E402

REPO = "re2omyd-admin/webroot"
TARGET = "http://www.mydskin.co.kr/sinsa/"
OLD_CAFE24 = "https://mydcompany.cafe24.com/sinsa/"

# 라이브 확인용 페이지(로고가 있는 페이지 전부)
PAGES = ("/", "/re2o.html", "/clinic.html", "/doctor.html", "/media.html", "/privacy.html",
         "/consultation.html", "/re2o-consultation-guide/")
UA = "Mozilla/5.0 (geo-re2omyd-brand-links)"

ANCHOR_RE = re.compile(r"<a\b[^>]*>")
HREF_RE = re.compile(r"""href=(["'])(?:/|index\.html)\1""")
BRAND_CLASS_RE = re.compile(r"""class=(["'])brand(?: brand-footer)?\1""")
HREF_ANY_RE = re.compile(r"""href=(["'])(.*?)\1""")

MESSAGE = ("fix: point brand/footer logos and remaining sinsa links to http://www.mydskin.co.kr/sinsa/"
           "\n\n- 좌상단 로고(a.brand)·푸터 로고(a.brand.brand-footer) href 를 http://www.mydskin.co.kr/sinsa/ 로 통일"
           f"\n- 남은 카페24 신사점 주소({OLD_CAFE24})도 같은 주소로 통일")


# ---------------------------------------------------------------- 치환
def rewrite(text: str) -> tuple[str, int, int]:
    """(바뀐 텍스트, 로고 링크 치환 수, 카페24 주소 치환 수)"""
    out: list[str] = []
    last = 0
    count = 0
    for m in ANCHOR_RE.finditer(text):
        tag = m.group(0)
        if not BRAND_CLASS_RE.search(tag) or not HREF_RE.search(tag):
            continue
        out.append(text[last:m.start()])
        out.append(HREF_RE.sub(f'href="{TARGET}"', tag))
        last = m.end()
        count += 1
    out.append(text[last:])
    new = "".join(out)
    n_cafe24 = new.count(OLD_CAFE24)
    return new.replace(OLD_CAFE24, TARGET), count, n_cafe24


def brand_hrefs(text: str) -> list[str]:
    found: list[str] = []
    for m in ANCHOR_RE.finditer(text):
        tag = m.group(0)
        if BRAND_CLASS_RE.search(tag):
            h = HREF_ANY_RE.search(tag)
            found.append(h.group(2) if h else "")
    return found


# ---------------------------------------------------------------- 라이브 확인
def _get_https(path: str, host: str = "re2omyd.com") -> tuple[int, str]:
    ctx = ssl.create_default_context()
    conn = http.client.HTTPSConnection(host, 443, timeout=25, context=ctx)
    try:
        conn.request("GET", path, headers={"User-Agent": UA, "Cache-Control": "no-cache, no-store",
                                           "Pragma": "no-cache"})
        resp = conn.getresponse()
        body = resp.read().decode("utf-8", "replace")
        return resp.status, body
    finally:
        conn.close()


def _page_ok(body: str) -> tuple[bool, str]:
    hrefs = brand_hrefs(body)
    if not hrefs:
        return False, "로고 링크를 찾지 못했습니다"
    bad = [h for h in hrefs if h != TARGET]
    left = body.count("mydcompany.cafe24.com")
    if bad or left:
        return False, f"로고 링크 {len(bad)}곳 다름 {bad[:2]}, 카페24 표기 {left}곳"
    return True, f"로고 링크 {len(hrefs)}곳 모두 {TARGET}, 카페24 표기 없음"


def http_check(tries: int = 4, delay: float = 20.0) -> bool:
    print("\n[4/4] 라이브 확인 (GitHub Pages 반영 대기)")
    all_ok = True
    for page in PAGES:
        ok, detail = False, ""
        for i in range(tries):
            try:
                status, body = _get_https(page)
                if status == 200:
                    ok, detail = _page_ok(body)
                    if ok:
                        break
                else:
                    detail = f"HTTP {status}"
            except Exception as exc:  # noqa: BLE001
                detail = f"{type(exc).__name__}: {exc}"
            if not ok and i < tries - 1:
                print(f"  … {page}: {detail} → {int(delay)}초 후 재확인({i + 1}/{tries - 1})")
                time.sleep(delay)
        print(f"  [{'OK' if ok else 'NG'}] {page}: {detail}")
        all_ok = all_ok and ok
    return all_ok


# ---------------------------------------------------------------- 동작
def run(dry_run: bool) -> int:
    _load_env(ROOT / ".env")
    token = (sys_path_token())
    if not token:
        print("[경고] `.env` 의 GITHUB_TOKEN 이 비어 있습니다. 비공개 쓰기는 안 되고, 이미 받아둔 사본으로만 확인합니다.")

    repo = GitRepo(ROOT / "workdir" / REPO.replace("/", "__"), f"https://github.com/{REPO}.git", token=token)
    print(f"[1/4] 소스 레포 최신화 — {REPO} · {repo.path}")
    try:
        repo.sync(required=not dry_run)
    except GitError as exc:
        print(f"  최신화 실패: {str(exc).splitlines()[-1][:300]}")
        print("  `.env` 의 GITHUB_TOKEN(contents 쓰기 권한)과 네트워크를 확인하세요.")
        return 1
    dirty = repo._git("status", "--porcelain")  # noqa: SLF001
    if dirty:
        print("  사본에 커밋되지 않은 변경이 있습니다. 자동화 파일과 섞이지 않도록 중단합니다:")
        print("   " + "\n   ".join(dirty.splitlines()[:10]))
        return 1

    print("\n[2/4] 바뀔 파일")
    files = {p.as_posix(): p.read_text(encoding="utf-8") for p in sorted(repo.path.rglob("*.html"))
             if ".git" not in p.parts}
    plan: dict[str, str] = {}
    for rel, text in files.items():
        new, n_brand, n_cafe24 = rewrite(text)
        if new != text:
            plan[rel] = new
            shown = Path(rel).resolve().relative_to(repo.path.resolve()).as_posix()
            print(f"  · {shown}: 로고 {n_brand}곳 · 카페24 {n_cafe24}곳")

    if not plan:
        print("  바꿀 파일이 없습니다(이미 통일됨).")
        return 0 if (dry_run or http_check()) else 1

    href_now = {rel: brand_hrefs(text) for rel, text in files.items()}
    missing = [Path(rel).resolve().relative_to(repo.path.resolve()).as_posix()
               for rel, hs in href_now.items() if not hs]
    if missing:
        print(f"  참고: 로고 링크가 없는 페이지 {len(missing)}개(그대로 둠): {', '.join(missing[:5])}")

    if dry_run:
        print("\n[3/4] --dry-run: 커밋·푸시를 하지 않았습니다.")
        print("[4/4] 건너뜀 (라이브 확인은 --verify)")
        return 0

    print("\n[3/4] 커밋 → main 머지 → 푸시")
    sha = repo.commit_and_merge(plan, MESSAGE)
    if sha is None:
        print("  변경이 없어 커밋하지 않았습니다.")
        return 0 if http_check() else 1
    print(f"  커밋: {sha[:10]}")
    try:
        repo.push()
    except GitError as exc:
        print(f"  푸시 실패: {str(exc).splitlines()[-1][:300]}")
        print("  커밋은 로컬 사본에 남아 있습니다. `.env` 의 GITHUB_TOKEN(contents 쓰기 권한)을 확인한 뒤"
              f" 다시 실행하거나 아래로 직접 푸시하세요:\n"
              f"    git -C workdir/re2omyd-admin__webroot push origin main")
        return 1
    print("  [OK] 푸시 완료")

    ok = http_check()
    print("\n되돌리려면: git -C workdir/re2omyd-admin__webroot revert " + sha[:10] + " && git -C workdir/re2omyd-admin__webroot push")
    return 0 if ok else 1


def sys_path_token() -> str | None:
    import os
    v = (os.getenv("GITHUB_TOKEN") or "").strip()
    return v or None


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="re2omyd.com 로고·푸터 로고와 남은 신사점 링크를 http://www.mydskin.co.kr/sinsa/ 로 통일")
    ap.add_argument("--dry-run", action="store_true", help="최신화 후 바뀔 파일만 확인(커밋·푸시 안 함)")
    ap.add_argument("--verify", action="store_true", help="레포 접속 없이 라이브 HTML 만 확인")
    args = ap.parse_args(argv)
    if args.verify:
        return 0 if http_check(tries=2, delay=5.0) else 1
    return run(dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
