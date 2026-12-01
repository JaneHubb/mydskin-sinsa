"""사이트의 디자인 규칙을 에디터에게 알려 주고, 패치가 그 규칙을 벗어났는지 검사한다(LLM 0토큰).

에디터는 HTML 만 보고 스타일시트는 보지 못한다. 그래서 그럴듯한 이름의 클래스를 지어내고(스타일이 없어 날것으로
보인다), 사이트에 표 스타일이 없는데 표를 넣고, 다른 문단의 서너 배 길이로 줄글을 써 왔다 — 내용이 맞아도
화면에서는 급히 붙인 티가 난다. 이 모듈은 두 가지를 한다.

1. `build_design_kit`: 후보 페이지가 실제로 불러오는 스타일시트를 읽어 '쓸 수 있는 클래스', '스타일이 있는 태그',
   '이 사이트의 보통 문단 길이'를 뽑아 에디터에게 넘긴다.
2. `design_violations`: 패치가 스타일 없는 새 클래스·인라인 style·스타일 없는 표·지나치게 긴 문단을 넣었으면
   검수(LLM)를 부르기 전에 반려한다.

스타일시트를 읽지 못하면(경로 없음·레포 밖) 빈 키트를 돌려주고, 그때는 스타일시트에 기대는 검사를 건너뛴다.
"""
from __future__ import annotations

import html as html_lib
import posixpath
import re

from .schemas import Violation

# 스타일이 따로 없으면 브라우저 기본 모양으로 나와 눈에 띄는 태그들.
STYLE_TAGS = ("table", "th", "td", "caption", "dl", "dt", "dd", "blockquote", "details", "summary", "figure",
              "figcaption")
PARAGRAPH_FLOOR, PARAGRAPH_CEIL = 200, 350  # 문단 길이 상한이 움직일 수 있는 범위(자)

_LINK = re.compile(r"<link\b[^>]*>", re.I)
_HREF = re.compile(r'href\s*=\s*["\']([^"\']+)["\']', re.I)
_CLASS_ATTR = re.compile(r'\bclass\s*=\s*(?:"([^"]*)"|\'([^\']*)\')', re.I)
_CSS_COMMENT = re.compile(r"/\*.*?\*/", re.S)
_CSS_CLASS = re.compile(r"\.(-?[_a-zA-Z][\w-]*)")
_SCRIPT = re.compile(r"<(script|style)\b.*?</\1>", re.S | re.I)
_TAGS = re.compile(r"<[^>]+>")
_BLOCK = re.compile(r"<(p|li|dd)\b[^>]*>(.*?)</\1>", re.S | re.I)
_ROOT_TAG = re.compile(r"<(?:html|body)\b[^>]*>", re.I)
_TABLE = re.compile(r"<table\b[^>]*>", re.I)
_STYLE_ATTR = re.compile(r"<[a-zA-Z][^>]*\sstyle\s*=", re.I)


def html_classes(html: str) -> set[str]:
    """HTML 에 쓰인 클래스 이름 전부."""
    return {c for a, b in _CLASS_ATTR.findall(html or "") for c in (a or b).split()}


def stylesheet_paths(html: str, file: str) -> list[str]:
    """그 페이지가 불러오는 **사이트 안** 스타일시트의 레포 경로(외부 CDN 은 뺀다)."""
    out: list[str] = []
    for tag in _LINK.findall(html or ""):
        if "stylesheet" not in tag.lower():
            continue
        m = _HREF.search(tag)
        href = (m.group(1) if m else "").split("?", 1)[0].split("#", 1)[0].strip()
        if not href or href.startswith(("http://", "https://", "//", "data:")):
            continue
        path = href.lstrip("/") if href.startswith("/") else posixpath.normpath(
            posixpath.join(posixpath.dirname(file), href))
        if path and not path.startswith("..") and path not in out:
            out.append(path)
    return out


def css_classes(css: str) -> set[str]:
    """스타일시트에 정의된 클래스 이름."""
    return set(_CSS_CLASS.findall(_CSS_COMMENT.sub("", css or "")))


def styled_tags(css: str) -> list[str]:
    """스타일시트가 태그 자체에 스타일을 준 것들(`table{…}`, `.prose td{…}` 등)."""
    body = _CSS_COMMENT.sub("", css or "")
    selectors = " ".join(re.findall(r"([^{}]+)\{", body))
    return [t for t in STYLE_TAGS if re.search(rf"(?<![\w.#-]){t}(?![\w-])", selectors)]


def _blocks(html: str) -> list[str]:
    """문단·목록 항목의 글자만(태그·스크립트 제외)."""
    body = _SCRIPT.sub(" ", html or "")
    return [re.sub(r"\s+", " ", html_lib.unescape(_TAGS.sub("", inner))).strip() for _tag, inner in _BLOCK.findall(body)]


def paragraph_limit(pages: list[str]) -> int:
    """이 사이트에서 '길다'고 볼 문단 길이(자). 기존 문단 길이의 상위 10% 지점의 1.5배, 200~350자 사이로 둔다.

    한두 개의 유난히 긴 문단(지난 자동 수정이 넣은 것 포함)에 끌려가지 않도록 최댓값이 아니라 분위수를 쓴다.
    """
    lengths = sorted(len(b) for page in pages for b in _blocks(page) if len(b) >= 20)
    if not lengths:
        return PARAGRAPH_CEIL
    p90 = lengths[min(len(lengths) - 1, int(len(lengths) * 0.9))]
    return max(PARAGRAPH_FLOOR, min(PARAGRAPH_CEIL, int(p90 * 1.5)))


_DUP_BLOCK = re.compile(r"<(p|li|dd|td)\b[^>]*>(.*?)</\1>", re.S | re.I)
DUP_MIN_CHARS = 20      # 이보다 짧은 글(단어·라벨)은 겹쳐도 문제 삼지 않는다
DUP_SIMILARITY = 0.9    # 이 이상 닮으면 같은 내용으로 본다
DUP_ALLOWED = 1         # 주의 문구 한 줄을 다시 적는 정도는 허용


def _dup_texts(html: str) -> list[str]:
    body = _SCRIPT.sub(" ", html or "")
    out = [re.sub(r"\s+", " ", html_lib.unescape(_TAGS.sub("", inner))).strip() for _t, inner in _DUP_BLOCK.findall(body)]
    return [t for t in out if len(t) >= DUP_MIN_CHARS]


def _dup_key(text: str) -> str:
    return re.sub(r"[\s.,·!?…:;()\[\]\"'“”‘’]|입니다$|합니다$", "", text)


def duplicate_blocks(old: str, new: str) -> list[str]:
    """새로 넣은 문단·표 칸 가운데 **그 페이지에 이미 있던 글과 같은 것**(예: 위 카드 내용을 표로 한 번 더 적음)."""
    import difflib
    from collections import Counter

    old_texts, new_texts = _dup_texts(old), _dup_texts(new)
    old_keys = [_dup_key(t) for t in old_texts]
    remaining = Counter(old_keys)
    fresh: list[str] = []
    for t in new_texts:                       # 원래 있던 글은 한 번씩 빼고, 남는 것이 이번에 새로 넣은 글
        k = _dup_key(t)
        if remaining[k] > 0:
            remaining[k] -= 1
        else:
            fresh.append(t)
    known = set(old_keys)
    dups = []
    for t in fresh:
        k = _dup_key(t)
        if k in known or any(abs(len(k) - len(o)) <= max(len(k), len(o)) * 0.2
                             and difflib.SequenceMatcher(None, k, o, autojunk=False).ratio() >= DUP_SIMILARITY
                             for o in known):
            dups.append(t)
    return dups


def duplicate_violations(file: str, old: str, new: str) -> list[Violation]:
    """같은 페이지 안의 중복(디자인 키트가 없어도 본다). 새 파일(old 가 빈 값)은 보지 않는다."""
    if not str(file).lower().endswith((".html", ".htm")) or not (old or "").strip():
        return []
    dups = duplicate_blocks(old, new)
    if len(dups) <= DUP_ALLOWED:
        return []
    sample = "; ".join(f"“{d[:30]}…”" for d in dups[:3])
    return [Violation(file=file, claim=sample[:200],
                      reason=f"중복: 이 페이지에 이미 있는 내용을 {len(dups)}곳에 다시 적었음 — 같은 말을 표·문단으로 "
                             "한 번 더 넣지 않는다. 기존 위치의 글을 고치거나, 새로 더할 내용만 적는다")]


def kit_problem(kit: dict | None, files: dict[str, str] | None = None) -> str:
    """디자인 검사를 제대로 못 하는 상황이면 그 이유(정상이면 빈 문자열). 조용히 건너뛰지 않도록 로그·리포트에 쓴다."""
    has_html = any(str(f).lower().endswith((".html", ".htm")) for f in (files or {"x.html": ""}))
    if not has_html:
        return ""
    if not kit or not kit.get("stylesheets"):
        return "스타일시트(CSS)를 찾지 못해 클래스·표 검사를 건너뜀 — 문단 길이·인라인 style·중복만 검사함"
    if not kit.get("classes"):
        return f"스타일시트({', '.join(kit['stylesheets'])})에서 클래스를 읽지 못해 클래스·표 검사를 건너뜀"
    return ""


def build_design_kit(repo, files: dict[str, str]) -> dict:
    """후보 페이지들이 쓰는 스타일시트에서 디자인 키트를 만든다. 스타일시트를 못 읽으면 `classes` 가 빈 목록이다."""
    sheets: list[str] = []
    for file, html in (files or {}).items():
        if str(file).lower().endswith((".html", ".htm")):
            for path in stylesheet_paths(html, file):
                if path not in sheets:
                    sheets.append(path)
    css_parts, found = [], []
    for path in sheets:
        try:
            css = repo.read(path) if repo is not None else None
        except Exception:  # noqa: BLE001 스타일시트 하나를 못 읽어도 나머지로 진행
            css = None
        if css:
            css_parts.append(css)
            found.append(path)
    css = "\n".join(css_parts)
    pages = [h for f, h in (files or {}).items() if str(f).lower().endswith((".html", ".htm"))]
    return {"stylesheets": found, "classes": sorted(css_classes(css)), "styled_tags": styled_tags(css),
            "paragraph_limit": paragraph_limit(pages)}


def editor_kit(kit: dict | None) -> dict:
    """에디터에게 넘길 모양(설명 포함)."""
    k = kit or {}
    return {"classes": k.get("classes") or [], "styled_tags": k.get("styled_tags") or [],
            "unstyled_tags": [t for t in STYLE_TAGS if t not in (k.get("styled_tags") or [])] if k.get("classes") else [],
            "paragraph_limit": int(k.get("paragraph_limit") or PARAGRAPH_CEIL)}


def design_violations(file: str, old: str, new: str, kit: dict | None) -> list[Violation]:
    """패치가 사이트 디자인 규칙을 벗어난 곳. HTML 파일만 본다."""
    if not str(file).lower().endswith((".html", ".htm")) or kit is None:
        return []
    out: list[Violation] = []
    known = set(kit.get("classes") or [])
    # <html>·<body> 의 클래스는 스크립트용 표식인 경우가 많아 검사하지 않는다
    added_classes = html_classes(_ROOT_TAG.sub("", new)) - html_classes(old)
    if known:
        unknown = sorted(added_classes - known)
        if unknown:
            out.append(Violation(file=file, claim=" ".join(unknown)[:200],
                                 reason="디자인: 스타일시트에 없는 클래스를 새로 썼음 — 스타일이 적용되지 않아 날것으로 보인다. "
                                        "`design_kit.classes` 에 있는 클래스와 이 페이지가 이미 쓰는 구성만 쓴다"))
    if len(_STYLE_ATTR.findall(new)) > len(_STYLE_ATTR.findall(old)):
        out.append(Violation(file=file, claim="style=", reason="디자인: 인라인 style 속성을 새로 넣었음 — 사이트 스타일시트의 클래스만 쓴다"))
    new_tables, old_tables = _TABLE.findall(new), _TABLE.findall(old)
    if known and len(new_tables) > len(old_tables) and "table" not in (kit.get("styled_tags") or []):
        for tag in new_tables:
            if tag not in old_tables and not (html_classes(tag) & known):
                out.append(Violation(file=file, claim=tag[:120],
                                     reason="디자인: 이 사이트 스타일시트에는 표(table) 스타일이 없음 — 표가 테두리·여백 없이 "
                                            "나온다. 이 페이지가 이미 쓰는 카드·목록 구성으로 같은 내용을 담는다"))
                break
    limit = int(kit.get("paragraph_limit") or PARAGRAPH_CEIL)
    before = set(_blocks(old))
    long_ones = [b for b in _blocks(new) if b not in before and len(b) > limit]
    if long_ones:
        sample = "; ".join(f"“{b[:30]}…”({len(b)}자)" for b in long_ones[:3])
        out.append(Violation(file=file, claim=sample[:200],
                             reason=f"디자인: 새 문단이 너무 김(이 사이트의 문단은 보통 {limit}자 이내) — 한 문단에 한 가지만 "
                                    f"담아 {limit}자 이내로 나누거나 목록·카드로 풀어 쓴다"))
    return out
