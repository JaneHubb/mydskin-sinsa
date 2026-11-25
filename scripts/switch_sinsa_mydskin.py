"""sinsa 표준 도메인 통일: `https://mydcompany.cafe24.com` → `http://www.mydskin.co.kr`

카페24 서버의 파일에 남아 있는 카페24 임시 도메인을 표준 도메인으로 일괄 치환한다.
같은 서버를 두 도메인이 함께 서비스하므로, 남은 `mydcompany.cafe24.com` 표기는
canonical·JSON-LD `@id`·sitemap·llms.txt 에서 표준 도메인과 어긋난 중복 신호가 된다.

대상 파일(`www/` 기준):
  robots.txt                 (Sitemap: http://www.mydskin.co.kr/sitemap.xml)
  sitemap.xml                (모든 <loc>)
  sinsa/index.html           (canonical, JSON-LD url)
  sinsa/skin-botox.html      (canonical, JSON-LD @id·url)
  sinsa/news.html            (canonical)
  sinsa/llms.txt             (페이지 링크)

사용법 (맥 터미널, 저장소 루트에서):
  python3 scripts/switch_sinsa_mydskin.py --dry-run   # 접속·백업·치환 개수만 확인 (업로드 안 함)
  python3 scripts/switch_sinsa_mydskin.py             # 백업 → 치환 → 업로드 → HTTP 검증
  python3 scripts/switch_sinsa_mydskin.py --verify     # 접속 없이 라이브 HTTP 상태만 확인

작업 전 원본은 `backups/cafe24_domain_switch_YYYYMMDD/` 에 같은 경로 구조로 남는다.
`.env` 접속 값과 SFTP 우선 + FTP 폴백(포트 3822)은 `scripts/disable_new_cafe24.py` 의
전송 계층을 그대로 쓴다.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from run import _load_env  # noqa: E402
from disable_new_cafe24 import _connect, _creds, _join, _web_base  # noqa: E402

OLD_HOST = "mydcompany.cafe24.com"
NEW_BASE = "http://www.mydskin.co.kr"          # 표준 도메인(http·www). https 는 인증서 없음
NEW_HOST = "www.mydskin.co.kr"

# 웹 루트 기준 상대 경로
FILES = [
    "robots.txt",
    "sitemap.xml",
    "sinsa/index.html",
    "sinsa/skin-botox.html",
    "sinsa/news.html",
    "sinsa/llms.txt",
]

# 필수 검증 URL(브리프): 카페24 표기 0건 + 표준 도메인 1건 이상
CHECK_URLS = [
    "http://www.mydskin.co.kr/sitemap.xml",
    "http://www.mydskin.co.kr/sinsa/",
    "http://www.mydskin.co.kr/sinsa/skin-botox.html",
    "http://www.mydskin.co.kr/sinsa/news.html",
]
# 참고 확인(검증 실패로 치지 않음)
EXTRA_URLS = [
    "http://www.mydskin.co.kr/robots.txt",
    "http://www.mydskin.co.kr/sinsa/llms.txt",
]
# 업로드 뒤 서버에 남은 표기가 있는지 훑을 디렉터리(웹 루트 기준)와 텍스트 확장자
SCAN_DIRS = ["sinsa"]
TEXT_EXT = (".html", ".htm", ".txt", ".xml", ".js", ".css", ".json", ".php")
UA = {"User-Agent": "Mozilla/5.0 (geo-domain-switch)"}


# ---------------------------------------------------------------- 치환
def rewrite(text: str) -> str:
    """카페24 도메인 표기를 표준 도메인으로 바꾼다(몇 번 돌려도 결과가 같다)."""
    text = text.replace("https://" + OLD_HOST, NEW_BASE)
    text = text.replace("http://" + OLD_HOST, NEW_BASE)
    text = text.replace("//" + OLD_HOST, "//" + NEW_HOST)   # 프로토콜 상대 표기
    return text.replace(OLD_HOST, NEW_HOST)                 # 스킴 없는 표기


def _counts(text: str) -> tuple[int, int]:
    return text.count(OLD_HOST), text.count(NEW_HOST + "/")


def _one_line(text: str, width: int = 150) -> str:
    """미리보기용: 연속 공백·줄바꿈을 한 칸으로 줄이고 너무 길면 자른다."""
    flat = " ".join(text.split())
    return flat if len(flat) <= width else flat[:width] + "…"


def diff_sample(before: str, limit: int = 3, width: int = 50) -> list[tuple[str, str]]:
    """바뀔 부분만 앞뒤 문맥과 함께 (전, 후)로 돌려준다(한 줄짜리 압축 HTML 대비)."""
    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()
    for m in re.finditer(re.escape(OLD_HOST), before):
        old_w = before[max(0, m.start() - width):min(len(before), m.end() + width)]
        if old_w in seen:
            continue
        seen.add(old_w)
        pairs.append((old_w, rewrite(old_w)))
        if len(pairs) >= limit:
            break
    return pairs


# ---------------------------------------------------------------- 백업
def _backup_dir() -> Path:
    stamp = dt.datetime.now().strftime("%Y%m%d")
    base = ROOT / "backups" / f"cafe24_domain_switch_{stamp}"
    if base.exists():
        base = ROOT / "backups" / f"cafe24_domain_switch_{stamp}_{dt.datetime.now():%H%M%S}"
    return base


# ---------------------------------------------------------------- HTTP
def fetch(url: str) -> tuple[object, str]:
    """(status, 본문 전체). 캐시 회피를 위해 타임스탬프 쿼리를 붙인다."""
    sep = "&" if "?" in url else "?"
    req = urllib.request.Request(f"{url}{sep}_={int(time.time())}", headers=UA)
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, ""
    except Exception as exc:  # noqa: BLE001
        return f"{type(exc).__name__}: {exc}", ""


def http_verify() -> bool:
    print("\nHTTP 검증 (카페24 표기 0건 · 표준 도메인 1건 이상)")
    ok = True
    for url in CHECK_URLS:
        status, body = fetch(url)
        old, new = _counts(body)
        good = status == 200 and old == 0 and new >= 1
        ok = ok and good
        print(f"  [{'OK ' if good else 'NG '}] {status} · {len(body):,}자 · "
              f"cafe24={old} · mydskin/sinsa={new} — {url}")
    print("  참고:")
    for url in EXTRA_URLS:
        status, body = fetch(url)
        old, new = _counts(body)
        print(f"    [{'OK ' if status == 200 and old == 0 else 'NG '}] {status} · "
              f"{len(body):,}자 · cafe24={old} · mydskin={new} — {url}")
    print("\n" + ("검증 통과: 표준 도메인으로 통일됐습니다." if ok
                  else "검증 실패: 위 NG 항목을 확인하세요(서버 캐시면 1~2분 뒤 --verify 재실행)."))
    return ok


def scan_remaining(t, base: str) -> list[tuple[str, int]]:
    """대상 파일 밖(sinsa/ 하위)에 남은 카페24 표기를 찾는다. (상대경로, 건수)"""
    hits: list[tuple[str, int]] = []
    for sub in SCAN_DIRS:
        path = _join(base, sub)
        if not (t.exists(path) and t.isdir(path)):
            continue
        try:
            entries = t.entries(path)
        except Exception as exc:  # noqa: BLE001
            print(f"  (목록 실패 {sub}: {type(exc).__name__})")
            continue
        for name, is_dir, size in entries:
            if is_dir or not name.lower().endswith(TEXT_EXT) or size > 2 * 1024 * 1024:
                continue
            try:
                text = t.read(f"{path}/{name}").decode("utf-8", "ignore")
            except Exception:  # noqa: BLE001
                continue
            if OLD_HOST in text:
                hits.append((f"{sub}/{name}", text.count(OLD_HOST)))
    return hits


# ---------------------------------------------------------------- 동작
def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="sinsa 표준 도메인을 http://www.mydskin.co.kr 로 통일")
    ap.add_argument("--dry-run", action="store_true", help="백업·치환 확인만 하고 업로드하지 않음")
    ap.add_argument("--verify", action="store_true", help="접속 없이 라이브 HTTP 상태만 확인")
    args = ap.parse_args(argv)

    if args.verify:
        return 0 if http_verify() else 1

    _load_env(ROOT / ".env")
    c = _creds()
    t = _connect(c)
    try:
        base = _web_base(t)
        print(f"웹 루트: {base or '.'}")

        print(f"\n[1/4] 원본 내려받기·치환 개수 확인 ({len(FILES)}개 파일)")
        plan: list[dict] = []
        for rel in FILES:
            remote = _join(base, rel)
            if not t.exists(remote):
                print(f"  [없음] {remote}")
                continue
            raw = t.read(remote)
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                print(f"  [건너뜀] {remote} (UTF-8 아님)")
                continue
            new = rewrite(text)
            old_n, new_n = _counts(text)
            plan.append({
                "rel": rel, "remote": remote, "before": text, "after": new,
                "old_hits": old_n, "new_hits": new_n,
                "changed": new != text, "size": len(raw),
                "sha256_before": hashlib.sha256(raw).hexdigest(),
            })
            print(f"  {rel}: cafe24={old_n} · 표준도메인={new_n} · "
                  f"{'치환 ' + str(old_n) + '건' if new != text else '변경 없음'}")

        changed = [p for p in plan if p["changed"]]
        if not plan:
            print("대상 파일을 하나도 읽지 못했습니다. `.env` 와 원격 경로를 확인하세요.")
            return 1
        if not changed:
            print("\n이미 모두 표준 도메인입니다. 업로드할 파일이 없습니다.")

        if changed:
            bdir = _backup_dir()
            print(f"\n[2/4] 원본 백업 → {bdir.relative_to(ROOT)}")
            for p in changed:
                dst = bdir / p["rel"]
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_text(p["before"], encoding="utf-8")
                print(f"  [백업] {p['rel']} ({p['size']:,} bytes)")
            manifest = {
                "created_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
                "remote_base": base or ".",
                "old_host": OLD_HOST,
                "new_base": NEW_BASE,
                "files": [
                    {"path": p["rel"], "old_hits": p["old_hits"], "new_hits": p["new_hits"],
                     "bytes": p["size"], "sha256_before": p["sha256_before"]}
                    for p in changed
                ],
            }
            (bdir / "_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        else:
            bdir = None

        if args.dry_run:
            print("\n[3/4] --dry-run 이므로 업로드하지 않습니다. 바뀔 부분 미리보기:")
            for p in changed:
                print(f"  · {p['rel']} ({p['old_hits']}건)")
                for old_w, new_w in diff_sample(p["before"]):
                    print(f"      - …{_one_line(old_w)}…")
                    print(f"      + …{_one_line(new_w)}…")
            print("\n[4/4] 건너뜀 (라이브 검증은 --verify 로 따로 실행)")
            return 0

        print("\n[3/4] 업로드")
        for p in changed:
            data = p["after"].encode("utf-8")
            t.put(p["remote"], data)
            back = t.read(p["remote"]).decode("utf-8", "replace")
            old_after = back.count(OLD_HOST)
            ok = back == p["after"]
            print(f"  [{'OK ' if ok else 'NG '}] {p['remote']} ({len(data):,} bytes) · "
                  f"업로드 후 cafe24={old_after}")
            if not ok:
                print("       경고: 다시 읽은 내용이 올린 내용과 다릅니다(전송 지연·캐시 가능).")
        if not changed:
            print("  (변경된 파일 없음)")

        print("\n[4/4] 검증")
        leftovers = scan_remaining(t, base)
        if leftovers:
            print("  주의: 대상 파일 밖에 카페24 표기가 남아 있습니다:")
            for rel, n in leftovers:
                print(f"    - {rel} ({n}건)")
        else:
            print("  sinsa/ 안에 남은 카페24 표기 없음")
        ok = http_verify()
        if bdir:
            print(f"\n백업: {bdir.relative_to(ROOT)}")
        return 0 if ok else 1
    finally:
        t.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
