"""상단 `마이디소개` 드롭다운의 `신사점` 링크를 `http://www.mydskin.co.kr/sinsa/` 로 통일

`/new/` 페이지(예: `www/new/01_myd/myd_01.php`)의 상단 메뉴 안에는

    <li class='dp2_menu3'><a href="https://mydcompany.cafe24.com/sinsa/" target="_blank" ...>
        <span>신사점</span></a></li>

처럼 신사점 링크가 옛 카페24 주소로 박혀 있다. 그 링크의 주소 **바이트만**
`http://www.mydskin.co.kr/sinsa/` 로 바꾼다.

상단 메뉴는 `/new/` 전 페이지가 함께 쓰는 include 파일에 들어 있으므로, 먼저
`www/new/01_myd/myd_01.php` 를 내려받아 `include` / `require` 경로를 읽고,
그 경로를 따라가며 `dp2_menu3` 와 `mydcompany.cafe24.com/sinsa` 가 **함께** 들어 있는
파일을 정확히 찾는다(같은 페이지 안의 다른 `dp2_menu3` 는 각 카테고리 메뉴라서
`dp2_menu3` 하나만으로는 대상이 아니다). 찾은 파일이 정확히 하나일 때만 쓴다.

사용법 (맥 터미널, 저장소 루트에서):
  python3 scripts/fix_header_sinsa_link.py --dry-run   # 내려받아 추적·치환 결과만 확인 (백업·업로드 안 함)
  python3 scripts/fix_header_sinsa_link.py             # 백업 → 치환 → 업로드 → 라이브 확인
  python3 scripts/fix_header_sinsa_link.py --verify    # 접속 없이 라이브 페이지만 확인
  python3 scripts/fix_header_sinsa_link.py --restore   # 가장 최근 백업 원본으로 되돌리기
  python3 scripts/fix_header_sinsa_link.py --pick www/new/inc/menu.php   # 대상 파일 직접 지정
  python3 scripts/fix_header_sinsa_link.py --all       # 신사점 링크가 든 파일이 여럿이면 전부

원본은 `backups/cafe24_header_YYYYMMDD/www/new/inc/menu.php` 처럼 **원격 경로 그대로**
바이트 그대로 남는다(`_manifest.json` 포함, 같은 날 다시 실행하면 `_HHMMSS` 로 새 폴더).
치환은 문자열이 아니라 바이트(`b"…"`) 단위라 EUC-KR 등 파일 인코딩을 건드리지 않는다.
`mydcompany.cafe24.com` 이라도 sinsa 로 가지 않는 다른 주소는 손대지 않는다.

`.env` 접속 값과 SFTP 우선 + FTP 폴백(포트 3822) 방식은 `scripts/fix_myd03_redirect.py` 의 것을
그대로 import 해 쓴다(전송 계층·`_upload` 재읽기 확인 포함). `listdir` 는 쓰지 않는다.
paramiko 가 없으면 FTP 로 자동 전환한다.
"""
from __future__ import annotations

import argparse
import datetime as dt
import http.client
import json
import posixpath
import re
import sys
import time
from pathlib import Path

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

# 시작점(로그인 위치 기준). 브리프는 앞의 경로이며, 없을 때만 뒤를 시도한다.
ENTRY = ("www/new/01_myd/myd_01.php", "new/01_myd/myd_01.php")
# 같은 상단 메뉴를 쓰는지 교차 확인할 페이지.
PEER = ("www/new/01_myd/myd_04.php", "new/01_myd/myd_04.php")

DOC_ROOT = "www"          # 로그인 위치 안에서 문서 루트에 해당하는 폴더 이름
MAX_DEPTH = 3             # include 추적 깊이
MAX_READS = 25            # 한 번 실행에서 원격에서 읽는 파일 수 상한

MENU_CLASS = b"dp2_menu3"                       # 상단 마이디소개 드롭다운의 클래스
LABEL = "신사점".encode("euc-kr")               # b"\xbd\xc5\xbb\xe7\xc1\xa1"
SPAN_LABEL = b"<span>" + LABEL + b"</span>"     # 상단 메뉴의 신사점 항목 표시
OLD_HOST_PATH = b"mydcompany.cafe24.com/sinsa"  # 옛 주소(스킴 무관) 판별용
OLD_HOST = b"mydcompany.cafe24.com"
NEW_URL = "http://www.mydskin.co.kr/sinsa/"
NEW_BYTES = NEW_URL.encode()

# 바꿀 표기 → 새 표기. `//` 표기는 `https://` 안에 포함되므로 뒤에 둔다.
OLD_LIST: list[tuple[bytes, bytes]] = [
    (b"https://mydcompany.cafe24.com/sinsa/", NEW_BYTES),
    (b"http://mydcompany.cafe24.com/sinsa/", NEW_BYTES),
    (b"//mydcompany.cafe24.com/sinsa/", NEW_BYTES),
]

# 라이브 확인 대상(브리프 지정 2개).
CHECKS = [
    ("www.mydskin.co.kr", "/new/01_myd/myd_01.php?pageNum=01&subNum=01"),
    ("www.mydskin.co.kr", "/new/01_myd/myd_04.php?pageNum=01&subNum=04"),
]

UA = "Mozilla/5.0 (geo-header-sinsa-link)"


# ---------------------------------------------------------------- include 추적
INCLUDE_KW = re.compile(rb"\b(?:include|include_once|require|require_once)\b", re.I)
STR_LIT = re.compile(rb"""(["'])([^"'\r\n]{1,200}?)\1""")


def include_specs(data: bytes) -> list[str]:
    """`include`/`require` 문 안의 따옴표 문자열을 경로 후보로 뽑는다.

    `include "../inc/menu.php";`
    `include_once($_SERVER['DOCUMENT_ROOT']."/new/inc/menu.php");`
    처럼 이어붙인 경우에도 따옴표 안 조각을 그대로 후보로 쓴다(앞의 `$_SERVER[...]` 는
    문서 루트로 해석).
    """
    specs: list[str] = []
    for m in INCLUDE_KW.finditer(data):
        seg = data[m.end():m.end() + 300]
        stops = [i for i in (seg.find(b";"), seg.find(b"\r"), seg.find(b"\n")) if i >= 0]
        seg = seg[:min(stops)] if stops else seg
        for sm in STR_LIT.finditer(seg):
            s = sm.group(2).decode("latin-1", "replace").strip()
            if not s:
                continue
            if ".php" in s.lower() or s.endswith("/"):
                if s not in specs:
                    specs.append(s)
    return specs


def resolve(base: str, spec: str) -> list[str]:
    """include 경로를 로그인 위치 기준 원격 경로 후보들로 바꾼다(PHP 해석 순서 흉내)."""
    s = spec.replace("\\", "/").strip()
    if not s or s.startswith(("http://", "https://", "ftp://")):
        return []
    out: list[str] = []
    if s.startswith("/"):
        out.append(posixpath.normpath(f"{DOC_ROOT}/{s.lstrip('/')}"))   # 문서 루트 기준
        out.append(posixpath.normpath(s.lstrip("/")))                   # 로그인 루트 기준
    else:
        out.append(posixpath.normpath(posixpath.join(posixpath.dirname(base), s)))
        for entry in ENTRY:                                             # PHP cwd = 시작 스크립트 폴더
            out.append(posixpath.normpath(posixpath.join(posixpath.dirname(entry), s)))
        out.append(posixpath.normpath(posixpath.join(DOC_ROOT, s)))
    clean: list[str] = []
    for p in out:
        if not p or p.startswith("..") or p.startswith("/") or p == ".":
            continue                    # 로그인 위치 밖으로 나가는 경로는 시도하지 않는다
        if p not in clean:
            clean.append(p)
    return clean


def is_target(data: bytes) -> bool:
    """상단 메뉴 파일 판별: `dp2_menu3` 와 옛 sinsa 주소가 같은 파일에 있어야 한다."""
    return MENU_CLASS in data and OLD_HOST_PATH in data


def _looks_text(data: bytes) -> bool:
    head = data[:4096]
    return b"\x00" not in head and b"<" in head


def _fetch(t, candidates: tuple[str, ...]) -> tuple[str, bytes]:
    errors: list[str] = []
    for remote in candidates:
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


def discover(t, entry_remote: str, entry_data: bytes) -> tuple[list[str], list[tuple[str, str]], dict[str, bytes]]:
    """include 를 따라가며 (신사점 링크가 든 파일들, 추적 기록, 읽은 내용 캐시)를 돌려준다."""
    found: list[str] = []
    ledger: list[tuple[str, str]] = []
    cache: dict[str, bytes] = {entry_remote: entry_data}
    queue: list[tuple[str, bytes, int]] = [(entry_remote, entry_data, 0)]
    seen = {entry_remote}
    reads = 1

    while queue and reads < MAX_READS:
        base, data, depth = queue.pop(0)
        if is_target(data):
            found.append(base)
            ledger.append((base, f"{len(data):,}B · 신사점 링크 있음"))
        elif base != entry_remote:
            ledger.append((base, f"{len(data):,}B"))
        if depth >= MAX_DEPTH:
            continue
        for spec in include_specs(data):
            read_ok = False
            for cand in resolve(base, spec):
                if cand in seen:
                    read_ok = True
                    continue
                seen.add(cand)
                if reads >= MAX_READS:
                    break
                try:
                    sub = t.read(cand)
                except Exception as exc:  # noqa: BLE001
                    ledger.append((cand, f"읽기 실패({type(exc).__name__})"))
                    continue
                reads += 1
                read_ok = True
                cache[cand] = sub
                if len(sub) > MAX_BYTES:
                    ledger.append((cand, "너무 큼"))
                    continue
                if not _looks_text(sub):
                    ledger.append((cand, "텍스트 아님"))
                    continue
                queue.append((cand, sub, depth + 1))
                break
            if not read_ok:
                ledger.append((spec, "포함 경로 확인 불가"))
    return found, ledger, cache


# ---------------------------------------------------------------- 치환
def rewrite(data: bytes) -> tuple[bytes, list[int]]:
    out = data
    counts: list[int] = []
    for old, new in OLD_LIST:
        n = out.count(old)
        if n:
            out = out.replace(old, new)
        counts.append(n)
    return out, counts


def leftovers(data: bytes) -> list[int]:
    """치환 후에도 남은 `mydcompany.cafe24.com/…sinsa` 위치(진짜 문제)."""
    hits: list[int] = []
    start = 0
    while True:
        pos = data.find(OLD_HOST, start)
        if pos < 0:
            return hits
        if b"sinsa" in data[max(0, pos - 10):pos + 80]:
            hits.append(pos)
        start = pos + len(OLD_HOST)


def _preview(chunk: bytes, width: int = 160) -> str:
    """표시용으로만 디코딩한다(파일 자체는 바이트 그대로 다룬다)."""
    try:
        text = chunk.decode("utf-8")
    except UnicodeDecodeError:
        text = chunk.decode("euc-kr", "replace")
    flat = " ".join(text.split())
    return flat if len(flat) <= width else flat[:width] + "…"


def change_windows(original: bytes, width: int = 70, limit: int = 6) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for old, new in OLD_LIST:
        start = 0
        while len(pairs) < limit:
            pos = original.find(old, start)
            if pos < 0:
                break
            start = pos + len(old)
            if old.startswith(b"//") and original[pos - 1:pos] == b":":
                continue                      # `https://` 안의 `//` 는 앞에서 이미 처리
            before = original[max(0, pos - width):pos + len(old) + width]
            after = before.replace(old, new)
            pairs.append((_preview(before), _preview(after)))
    return pairs


# ---------------------------------------------------------------- 백업
def _backup_dir() -> Path:
    base = ROOT / "backups" / f"cafe24_header_{dt.datetime.now():%Y%m%d}"
    if base.exists():
        base = ROOT / "backups" / f"cafe24_header_{dt.datetime.now():%Y%m%d_%H%M%S}"
    return base


def _latest_backup() -> Path | None:
    root = ROOT / "backups"
    if not root.exists():
        return None
    found = sorted((p for p in root.glob("cafe24_header_*") if (p / "_manifest.json").is_file()),
                   key=lambda p: p.name)
    return found[-1] if found else None


# ---------------------------------------------------------------- 라이브 확인
HREF = re.compile(rb"""href\s*=\s*["']([^"']*)["']""", re.I)
A_BLOCK = re.compile(rb"<a\b[^>]*>.*?</a>", re.I | re.S)


def _get(host: str, path: str, tries: int = 3, delay: float = 3.0) -> tuple[object, bytes]:
    last: object = "요청 없음"
    for i in range(tries):
        url_path = path if i == 0 else f"{path}&_={int(time.time())}"
        conn = None
        try:
            conn = http.client.HTTPConnection(host, 80, timeout=20)
            conn.request("GET", url_path, headers={
                "User-Agent": UA,
                "Cache-Control": "no-cache, no-store",
                "Pragma": "no-cache",
                "Accept-Encoding": "identity",
            })
            resp = conn.getresponse()
            status = resp.status
            body = resp.read()
            if status == 200 and body:
                return status, body
            last = status
        except Exception as exc:  # noqa: BLE001
            last = f"{type(exc).__name__}: {exc}"
        finally:
            if conn is not None:
                conn.close()
        if i < tries - 1:
            time.sleep(delay)          # 업로드 직후 캐시·반영 지연 대비
    return last, b""


def _sinsa_anchors(data: bytes) -> list[str]:
    """상단 메뉴의 `<span>신사점</span>` 항목 a 태그 href 목록.

    본문 기사 제목(`[신사점] …`)이나 `<option value="신사점">` 처럼 메뉴가 아닌 곳의
    같은 글자는 세지 않는다. `<span>` 표기가 하나도 없을 때만 글자 기준으로 넓힌다.
    """
    blocks = [m.group(0) for m in A_BLOCK.finditer(data)]
    hrefs = []
    for block in blocks:
        if SPAN_LABEL not in block:
            continue
        h = HREF.search(block)
        hrefs.append(h.group(1).decode("latin-1", "replace") if h else "")
    if hrefs:
        return hrefs
    for block in blocks:
        if LABEL not in block:
            continue
        h = HREF.search(block)
        hrefs.append(h.group(1).decode("latin-1", "replace") if h else "")
    return hrefs


def _same_url(href: str, want: str) -> bool:
    return href.strip().rstrip("/").lower() == want.rstrip("/").lower()


def http_check(want_new: bool = True, tries: int = 3, delay: float = 3.0) -> bool:
    print("\n[라이브 확인] 리다이렉트 미추적 · 두 페이지의 상단 메뉴를 직접 읽습니다")
    all_ok = True
    for host, path in CHECKS:
        status, body = _get(host, path, tries=tries, delay=delay)
        label = f"  GET http://{host}{path}"
        if not body:
            print(f"{label}\n    [NG] 조회 실패 ({status})")
            all_ok = False
            continue
        anchors = _sinsa_anchors(body)
        new_n = sum(1 for h in anchors if _same_url(h, NEW_URL))
        old_n = sum(1 for h in anchors if OLD_HOST_PATH.decode() in h)
        page_old = body.count(OLD_HOST_PATH)
        page_new = body.count(NEW_BYTES)
        print(f"{label} → {status} · {len(body):,}B")
        print(f"    신사점 링크 {len(anchors)}개 (새 주소 {new_n} · 옛 주소 {old_n})"
              f" · 페이지 전체 옛 주소 {page_old}건 · 새 주소 {page_new}건")
        ok = (not want_new and old_n >= 1) or (want_new and len(anchors) > 0 and new_n > 0 and page_old == 0)
        if ok:
            print("    [OK]")
        else:
            print("    [NG] 기대값: " + ("신사점 링크가 " + NEW_URL + " 이고 옛 주소 0건"
                                          if want_new else "신사점 링크가 옛 주소"))
            if want_new and len(anchors) == 0:
                print("         신사점 링크를 못 찾았습니다 — `--dry-run` 으로 대상 파일을 다시 확인하세요.")
            elif want_new:
                print("         서버 캐시·반영 지연이면 1~2분 뒤 `--verify` 로 다시 확인하세요.")
            all_ok = False
    return all_ok


# ---------------------------------------------------------------- 동작
def _print_ledger(ledger: list[tuple[str, str]]) -> None:
    if not ledger:
        print("    (include 문을 찾지 못했습니다)")
        return
    for path, note in ledger:
        print(f"    - {path} · {note}")


def run_apply(dry_run: bool, pick: str | None, allow_all: bool) -> int:
    _load_env(ROOT / ".env")
    t = _connect(_creds())
    bdir: Path | None = None
    try:
        print(f"\n[1/5] 상단 메뉴 파일 찾기 ({t.name}) — {ENTRY[0]} 부터 include 추적")
        entry_remote, entry = _fetch(t, ENTRY)
        print(f"  시작 파일: {entry_remote} · {len(entry):,} bytes · sha256 {sha256(entry)}")

        found, ledger, cache = discover(t, entry_remote, entry)
        print("  추적 결과:")
        _print_ledger(ledger)

        # 같은 상단 메뉴를 쓰는 다른 페이지에서도 같은 파일이 나오는지 교차 확인
        peer_found: list[str] = []
        try:
            peer_remote, peer = _fetch(t, PEER)
            if is_target(peer):
                peer_found = [peer_remote]
                cache[peer_remote] = peer
                print(f"  참고: {peer_remote} 에 신사점 링크가 직접 들어 있습니다.")
            else:
                peer_found, peer_ledger, peer_cache = discover(t, peer_remote, peer)
                cache.update(peer_cache)
                print(f"  참고: {peer_remote} 추적 결과 → "
                      + (", ".join(peer_found) if peer_found else "신사점 링크가 든 파일 없음"))
        except SystemExit:
            print(f"  참고: {PEER[0]} 는 읽지 못했습니다(교차 확인 생략).")

        if pick:
            targets = [pick.lstrip("/")]
            if targets[0] not in cache:
                try:
                    data = t.read(targets[0])
                except Exception as exc:  # noqa: BLE001
                    sys.exit(f"{targets[0]} 를 읽지 못했습니다: {type(exc).__name__}: {exc}")
                if len(data) > MAX_BYTES:
                    sys.exit(f"{targets[0]} 가 너무 큽니다. 손대지 않습니다.")
                cache[targets[0]] = data
            if not is_target(cache[targets[0]]):
                print(f"  [중단] {targets[0]} 안에 `dp2_menu3` + `{OLD_HOST_PATH.decode()}` 가 없습니다.")
                print(f"    미리보기: {_preview(cache[targets[0]], 200)}")
                return 1
            print(f"  대상 지정(--pick): {targets[0]}")
        else:
            targets = sorted(set(found))

        if not targets:
            print("\n  신사점 링크가 든 파일을 찾지 못했습니다. 업로드하지 않습니다.")
            print("  (이미 바뀌었거나, include 경로가 변수로 되어 있어 따라갈 수 없는 경우입니다.)")
            print("  지금 라이브 상태를 확인합니다:")
            ok = http_check()
            if ok:
                print("  → 라이브는 이미 새 주소입니다. 더 할 일이 없습니다.")
            else:
                print("  → 위 추적 결과의 '포함 경로 확인 불가' include 문을 확인하거나,"
                      " `--pick www/new/inc/menu.php` 처럼 대상 파일을 직접 지정해 보세요.")
            return 0 if ok else 1

        if len(targets) > 1 and not allow_all:
            print(f"\n  신사점 링크가 든 파일이 {len(targets)}개입니다. 한 파일만 바꾸려면 `--pick 경로`,"
                  " 전부 바꾸려면 `--all` 로 다시 실행하세요:")
            for p in targets:
                print(f"    - {p}")
            return 1

        if len(targets) == 1 and peer_found and targets[0] not in peer_found:
            print(f"  주의: {peer_found[0]} 에도 신사점 링크가 있습니다. 함께 바꾸려면 `--all`.")

        # ---------------------------------------------------------- [2/5] 계획
        print(f"\n[2/5] 치환 계획 ({len(targets)}개 파일)")
        plans: list[tuple[str, bytes, bytes, list[int]]] = []
        for remote in targets:
            original = cache[remote]
            new, counts = rewrite(original)
            hits = sum(counts)
            if hits == 0:
                if NEW_BYTES in original:
                    print(f"  {remote}: 이미 {NEW_URL} 입니다.")
                    continue
                print(f"  [중단] {remote} 에서 바꿀 주소를 찾지 못했습니다.")
                return 1
            bad = leftovers(new)
            if bad:
                print(f"  [중단] {remote}: 치환 후에도 옛 sinsa 주소가 {len(bad)}곳 남습니다.")
                return 1
            rest = new.count(OLD_HOST)
            print(f"  {remote} · {len(original):,}B → {len(new):,}B · 치환 {hits}곳"
                  f" (https {counts[0]} · http {counts[1]} · // {counts[2]})"
                  + (f" · 참고: sinsa 아닌 cafe24 표기 {rest}곳은 그대로" if rest else ""))
            for before, after in change_windows(original):
                print(f"      - {before}")
                print(f"      + {after}")
            plans.append((remote, original, new, counts))

        if not plans:
            print("  바꿀 것이 없습니다. 라이브 상태만 확인합니다.")
            return 0 if http_check() else 1

        if dry_run:
            print("\n[3/5] --dry-run: 백업·업로드를 하지 않았습니다.")
            print("[4/5] 건너뜀 · [5/5] 건너뜀 (라이브 확인은 --verify)")
            return 0

        # ---------------------------------------------------------- [3/5] 백업
        bdir = _backup_dir()
        bdir.mkdir(parents=True, exist_ok=True)
        manifest: dict = {
            "created_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "transport": t.name,
            "new": NEW_URL,
            "old": [old.decode() for old, _ in OLD_LIST],
            "files": [],
        }
        for remote, original, new, counts in plans:
            local = bdir / remote
            local.parent.mkdir(parents=True, exist_ok=True)
            local.write_bytes(original)                       # 원본 바이트 그대로
            manifest["files"].append({
                "remote": remote,
                "file": remote,
                "bytes_before": len(original),
                "sha256_before": sha256(original),
                "bytes_after": len(new),
                "sha256_after": sha256(new),
                "replaced": dict(zip(("https", "http", "protocol_relative"), counts)),
            })
        (bdir / "_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                                             encoding="utf-8")
        print(f"\n[3/5] 원본 백업 → {bdir.relative_to(ROOT)} (바이트 그대로, _manifest.json 포함)")

        # ---------------------------------------------------------- [4/5] 업로드
        print("[4/5] 업로드")
        for remote, _original, new, _counts in plans:
            print(f"  {remote} · {len(new):,} bytes · sha256 {sha256(new)}")
            if not _upload(t, remote, new):
                print("  업로드 결과가 올린 내용과 다릅니다. `--restore` 로 되돌릴 수 있습니다.")
                return 1
            print("  [OK] 업로드 후 다시 읽은 내용 일치")
    finally:
        t.close()

    # ---------------------------------------------------------- [5/5] 라이브 확인
    print("\n[5/5] 라이브 확인")
    ok = http_check()
    if bdir is not None:
        print(f"\n백업: {bdir.relative_to(ROOT)}  (되돌리기: python3 scripts/fix_header_sinsa_link.py --restore)")
    return 0 if ok else 1


def run_restore() -> int:
    bdir = _latest_backup()
    if bdir is None:
        print("복원할 백업이 없습니다: backups/cafe24_header_*/_manifest.json")
        return 1
    manifest = json.loads((bdir / "_manifest.json").read_text(encoding="utf-8"))
    files = manifest.get("files") or []
    if not files:
        print(f"{bdir.relative_to(ROOT)}/_manifest.json 에 복원할 파일이 없습니다.")
        return 1
    print(f"복원 백업: {bdir.relative_to(ROOT)} ({manifest.get('created_at', '?')})")

    _load_env(ROOT / ".env")
    t = _connect(_creds())
    try:
        for item in files:
            remote = item["remote"]
            data = (bdir / item["file"]).read_bytes()
            print(f"  {remote} ← {len(data):,} bytes · sha256 {sha256(data)}")
            current = t.read(remote)
            if current == data:
                print("    이미 백업 원본과 같습니다.")
                continue
            if not _upload(t, remote, data):
                print("    복원 업로드 결과가 다릅니다.")
                return 1
            print("    [OK] 백업 원본으로 되돌렸습니다.")
    finally:
        t.close()
    return 0 if http_check(want_new=False) else 1


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(
        description="상단 마이디소개 드롭다운의 신사점 링크를 http://www.mydskin.co.kr/sinsa/ 로 통일")
    ap.add_argument("--dry-run", action="store_true", help="추적·치환 결과만 확인(백업·업로드 안 함)")
    ap.add_argument("--verify", action="store_true", help="접속 없이 라이브 페이지만 확인")
    ap.add_argument("--restore", action="store_true", help="가장 최근 백업 원본으로 되돌리기")
    ap.add_argument("--pick", metavar="원격경로", help="대상 파일 직접 지정(예: www/new/inc/menu.php)")
    ap.add_argument("--all", action="store_true", help="신사점 링크가 든 파일이 여럿이면 전부 치환")
    args = ap.parse_args(argv)

    if args.verify:
        return 0 if http_check() else 1
    if args.restore:
        return run_restore()
    return run_apply(dry_run=args.dry_run, pick=args.pick, allow_all=args.all)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
