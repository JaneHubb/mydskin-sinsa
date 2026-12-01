"""검수(Verifier)용 Python 사전 체크(LLM 0토큰): 보호 파일 침범, 금지어, HTML 깨짐, 근거 인용, diff 적용."""
from __future__ import annotations

import difflib
import fnmatch
import json
import posixpath
import re
from html.parser import HTMLParser

from .design_kit import design_violations, duplicate_violations
from .schemas import Patch, Violation


class PatchError(ValueError):
    pass


def norm_path(path: str) -> str:
    return posixpath.normpath(path.replace("\\", "/")).lstrip("/")


def match_protected(path: str, patterns: list[str]) -> bool:
    """'/'가 있는 패턴은 전체 경로에, 없는 패턴은 파일명에만 적용한다.
    (예: '*consult*'는 consultation.html은 막지만 re2o-consultation-guide/index.html은 막지 않는다.)"""
    base = path.rsplit("/", 1)[-1]
    return any(fnmatch.fnmatch(path if "/" in pat else base, pat) for pat in patterns)


def is_protected(path: str, profile: dict) -> bool:
    p = norm_path(path)
    if p.startswith("..") or p in ("", "."):
        return True
    return match_protected(p, profile.get("protected_files", []))


def is_editable(path: str, profile: dict) -> bool:
    p = norm_path(path)
    return any(p in profile.get(k, []) for k in ("editable_pages", "geo_files", "doc_files"))


def editable_files(profile: dict) -> list[str]:
    """수정 가능한 파일 목록(프로필 순서 그대로, 중복·보호 파일 제외). 에디터가 고를 수 있는 후보의 원본이다."""
    out: list[str] = []
    for k in ("focus_pages", "editable_pages", "geo_files", "doc_files"):
        for f in profile.get(k) or []:
            p = norm_path(f)
            if p and p not in out and not is_protected(p, profile):
                out.append(p)
    return out


# ---------- diff 적용 ----------
# 1) 일반 unified diff hunk:  "@@ -10,3 +10,3 @@" + 문맥(' ')/삭제('-')/추가('+') 줄
# 2) 부분 치환 hunk:          "@@ inline @@" + '-' 줄(바꿀 원문 조각) + '+' 줄(새 조각)
#    한 줄이 수 KB인 압축 HTML/JSON-LD에서 줄 전체를 재현하지 않고 필요한 조각만 바꾼다.
#    원문 조각은 파일에서 정확히 1번만 나와야 한다.
_HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_INLINE = re.compile(r"^@@\s*inline\b", re.I)


def _parse_hunks(diff: str) -> list[tuple[str, int, list[tuple[str, str]]]]:
    hunks: list[tuple[str, int, list[tuple[str, str]]]] = []
    for line in diff.splitlines():
        if line.startswith("@@"):
            if _INLINE.match(line):
                hunks.append(("inline", 0, []))
            else:
                m = _HUNK.match(line)
                hunks.append(("lines", int(m.group(2)) if m else 0, []))
        elif not hunks or line.startswith("\\") or line.startswith(("--- ", "+++ ")):
            continue  # 파일 헤더, "\ No newline" 무시
        elif line[:1] in ("+", "-", " "):
            hunks[-1][2].append((line[0], line[1:]))
        else:
            hunks[-1][2].append((" ", line))  # 앞 공백이 잘린 문맥 줄
    if not hunks:
        raise PatchError("diff hunk(@@)가 없습니다")
    return hunks


def _find(lines: list[str], block: list[str], start: int) -> int:
    for norm in (str.rstrip, str.strip):
        b = [norm(x) for x in block]
        for begin in (start, 0):
            for i in range(begin, len(lines) - len(b) + 1):
                if [norm(x) for x in lines[i : i + len(b)]] == b:
                    return i
    return -1


def _apply_inline(text: str, ops: list[tuple[str, str]]) -> str:
    old = "\n".join(t for tag, t in ops if tag in (" ", "-"))
    new = "\n".join(t for tag, t in ops if tag in (" ", "+"))
    if not old:
        raise PatchError("inline hunk의 원문 조각('-')이 비어 있습니다")
    n = text.count(old)
    if n != 1:
        raise PatchError(f"inline 원문 조각이 {n}번 나옵니다(정확히 1번이어야 함): {old[:80]!r}")
    return text.replace(old, new, 1)


def apply_unified_diff(original: str, diff: str) -> str:
    """줄 번호가 틀려도 문맥으로 위치를 찾는 관대한 적용기. 문맥 불일치 시 PatchError."""
    text = original
    for kind, new_start, ops in _parse_hunks(diff):
        if kind == "inline":
            text = _apply_inline(text, ops)
            continue
        trailing_nl = text.endswith("\n") or text == ""
        lines = text.split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        old = [t for tag, t in ops if tag in " -"]
        new = [t for tag, t in ops if tag in " +"]
        if not old:
            idx = min(max(new_start - 1, 0), len(lines)) if lines else 0
        else:
            idx = _find(lines, old, 0)
            if idx < 0:
                raise PatchError(f"문맥 불일치(긴 한 줄이면 '@@ inline @@' hunk 사용): {old[0][:60]!r}")
        lines[idx : idx + len(old)] = new
        text = "\n".join(lines) + ("\n" if trailing_nl and lines else "")
    return text


# ---------- HTML 무결성 ----------
_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
_OPTIONAL = {"p", "li", "td", "tr", "th", "tbody", "thead", "tfoot", "option", "dt", "dd", "colgroup", "html", "head", "body"}


class _Balance(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack: list[str] = []
        self.errors = 0

    def handle_starttag(self, tag, attrs):
        if tag not in _VOID:
            self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        pass

    def handle_endtag(self, tag):
        if tag in _VOID:
            return
        if tag not in self.stack:
            self.errors += tag not in _OPTIONAL
            return
        while self.stack:
            t = self.stack.pop()
            if t == tag:
                break
            self.errors += t not in _OPTIONAL


def html_error_count(html: str) -> int:
    p = _Balance()
    p.feed(html)
    p.close()
    return p.errors + sum(t not in _OPTIONAL for t in p.stack)


_JSONLD = re.compile(r"<script[^>]*application/ld\+json[^>]*>(.*?)</script>", re.S | re.I)
_TAG = re.compile(r"<[^>]+>")
_WORD = re.compile(r"[0-9A-Za-z가-힣]{2,}")
_ATTR_TEXT = re.compile(r"\b(?:alt|title|content|aria-label|placeholder)\s*=\s*(?:\"([^\"]*)\"|'([^']*)')", re.I)


def strip_tags(s: str) -> str:
    return _TAG.sub(" ", s)


def claim_text(s: str) -> str:
    """사용자·크롤러에게 읽히는 문구: 본문 텍스트 + alt/title/meta content 등 속성 값."""
    attrs = " ".join(a or b for a, b in _ATTR_TEXT.findall(s))
    return (strip_tags(s) + " " + attrs).strip()


CHANGE_CHECK_MIN_CHARS = 1500   # 이보다 짧은 파일(새 파일 포함)은 크기 검사를 하지 않는다
CHANGE_MIN_REMOVED = 1200       # 파일이 작아도 이만큼까지는 지울 수 있다
CHANGE_MIN_ADDED = 4000         # 파일이 작아도 이만큼까지는 더할 수 있다
_PIECE = re.compile(r"<[^>]*>|[^<]+")


def changed_chars(old: str, new: str) -> tuple[int, int]:
    """(추가된 글자 수, 삭제된 글자 수). 태그·글 조각 단위로 비교하므로 한 줄짜리 긴 HTML 도 정확히 잰다."""
    a, b = _PIECE.findall(old or ""), _PIECE.findall(new or "")
    added = removed = 0
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op in ("replace", "delete"):
            removed += sum(len(x) for x in a[i1:i2])
        if op in ("replace", "insert"):
            added += sum(len(x) for x in b[j1:j2])
    return added, removed


def changed_lines(old: str, new: str) -> tuple[list[str], list[str]]:
    added, removed = [], []
    for l in difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=0):
        if l.startswith("+") and not l.startswith("+++"):
            added.append(l[1:])
        elif l.startswith("-") and not l.startswith("---"):
            removed.append(l[1:])
    return added, removed


def changed_fragments(old: str, new: str, context: int = 60, merge_gap: int = 80) -> list[dict]:
    """바뀐 부분만 글자 단위로 잘라 앞뒤 문맥과 함께 돌려준다(긴 압축 줄에서도 검수 대상이 작아진다)."""
    out = []
    sm_lines = difflib.SequenceMatcher(None, old.splitlines(keepends=True), new.splitlines(keepends=True), autojunk=False)
    for tag, i1, i2, j1, j2 in sm_lines.get_opcodes():
        if tag == "equal":
            continue
        a = "".join(sm_lines.a[i1:i2])
        b = "".join(sm_lines.b[j1:j2])
        sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
        spans = [(x1, x2, y1, y2) for t, x1, x2, y1, y2 in sm.get_opcodes() if t != "equal"]
        groups: list[list[int]] = []
        for x1, x2, y1, y2 in spans:
            if groups and x1 - groups[-1][1] <= merge_gap and y1 - groups[-1][3] <= merge_gap:
                groups[-1][1], groups[-1][3] = x2, y2
            else:
                groups.append([x1, x2, y1, y2])
        for x1, x2, y1, y2 in groups:
            out.append({
                "before": a[max(0, x1 - context): x2 + context].strip(),
                "after": b[max(0, y1 - context): y2 + context].strip(),
            })
    return out


def _snippet(text: str, m: re.Match, pad: int = 50) -> str:
    return text[max(0, m.start() - pad): m.end() + pad].replace("\n", " ").strip()


def check_contents(originals: dict[str, str], new_contents: dict[str, str], profile: dict, rules: dict,
                   strict_omission_check: bool = False) -> list[Violation]:
    """최종 파일 내용 기준 검사. LLM 패치와 온보딩 자동 수정안 모두 이 함수를 통과해야 한다."""
    out: list[Violation] = []
    for file, new in new_contents.items():
        old = originals.get(file, "")
        if is_protected(file, profile):
            out.append(Violation(file=file, claim=file, reason="보호 파일 침범"))
            continue
        if not is_editable(file, profile):
            out.append(Violation(file=file, claim=file, reason="수정 가능 파일 목록에 없는 파일"))
            continue
        added, removed = changed_lines(old, new)
        # 금지어: 새 내용에서 등장 횟수가 늘어난 경우만 위반(긴 줄 안에 원래 있던 단어는 문제 삼지 않음)
        for rule in rules.get("banned_patterns", []):
            pat = re.compile(rule["pattern"], re.I)
            if len(pat.findall(new)) > len(pat.findall(old)):
                m = next((m for line in added if (m := pat.search(line))), None) or pat.search(new)
                out.append(Violation(file=file, claim=_snippet(m.string, m)[:200], reason=f"금지어({rule['id']}): '{m.group(0)}'"))
        ratio = rules.get("max_changed_ratio", 0.3)
        # 변경 크기는 **글자 수**로 잰다 — 한 줄에 수천 자가 들어 있는 페이지는 줄 수로는 크기를 알 수 없다.
        # 삭제·추가 모두 파일의 `max_changed_ratio`(기본 30%)까지. 짧은 페이지에 새 FAQ/섹션을 더할 수 있도록
        # 추가는 최소 4,000자까지는 허용한다. (글이 길다고 성적이 좋아지지 않는다 — 한 주에 크게 늘릴 이유가 없다.)
        n_old = len(old)
        if n_old >= CHANGE_CHECK_MIN_CHARS:
            added_chars, removed_chars = changed_chars(old, new)
            max_removed = max(CHANGE_MIN_REMOVED, int(n_old * ratio))
            max_added = max(CHANGE_MIN_ADDED, int(n_old * ratio))
            if removed_chars > max_removed or added_chars > max_added:
                out.append(Violation(file=file, claim=file,
                                     reason=f"변경 범위 과다(기존 삭제 {removed_chars:,}자 / 추가 {added_chars:,}자 — "
                                            f"허용: 삭제 {max_removed:,}자 · 추가 {max_added:,}자)"))
        if file.lower().endswith((".html", ".htm")):
            if html_error_count(new) > html_error_count(old):
                out.append(Violation(file=file, claim=file, reason="HTML 깨짐: 닫히지 않았거나 짝이 맞지 않는 태그"))
            for m in _JSONLD.finditer(new):
                try:
                    json.loads(m.group(1))
                except ValueError:
                    out.append(Violation(file=file, claim=m.group(1).strip()[:120], reason="HTML 깨짐: JSON-LD 파싱 실패"))
        if strict_omission_check:
            for kw in rules.get("caution_keywords", []):
                if new.count(kw) < old.count(kw):
                    m = re.search(re.escape(kw), "\n".join(removed)) if removed else None
                    claim = _snippet("\n".join(removed), m) if m else kw
                    out.append(Violation(file=file, claim=claim[:200], reason=f"단점/주의 문구 누락('{kw}')"))
    return out


def run_prechecks(originals: dict[str, str], patches: list[Patch], brand_facts: dict, profile: dict, rules: dict,
                  strict_omission_check: bool = False, design_kit: dict | None = None
                  ) -> tuple[list[Violation], dict[str, str]]:
    """반환: (위반 목록, 패치 적용 후 파일 내용). `design_kit` 을 주면 사이트 디자인 규칙도 본다(`agents/design_kit.py`)."""
    facts = {f["fact_id"]: f for f in brand_facts.get("facts", [])}
    out: list[Violation] = []
    patched: dict[str, str] = {}
    cited: dict[str, set[str]] = {}
    for p in patches:
        file = norm_path(p.file)
        if is_protected(file, profile):
            out.append(Violation(file=p.file, claim=p.file, reason="보호 파일 침범"))
            continue
        old = originals.get(file, "")
        try:
            patched[file] = apply_unified_diff(patched.get(file, old), p.diff)
        except PatchError as e:
            out.append(Violation(file=file, claim="diff", reason=f"패치 적용 실패: {e}"))
            continue
        cited.setdefault(file, set()).update(p.cited_fact_ids)
        for fid in p.cited_fact_ids:
            if fid not in facts:
                out.append(Violation(file=file, claim=fid, reason="brand_facts에 없는 fact_id 인용"))
            elif facts[fid].get("conflict"):
                out.append(Violation(file=file, claim=fid, reason="도메인 간 불일치(conflict) 팩트는 사람 확인 전 인용 불가"))
    for file, new in patched.items():
        old = originals.get(file, "")
        frags = changed_fragments(old, new)
        new_words = set(_WORD.findall(claim_text(" ".join(f["after"] for f in frags)))) - set(_WORD.findall(claim_text(old)))
        if new_words and not cited.get(file):
            out.append(Violation(file=file, claim=" ".join(sorted(new_words))[:200], reason="새 문구에 fact_id 근거 인용 없음"))
    out += check_contents(originals, patched, profile, rules, strict_omission_check)
    for file, new in patched.items():  # 스타일 없는 클래스·표, 인라인 style, 지나치게 긴 문단
        out += design_violations(file, originals.get(file, ""), new, design_kit)
        out += duplicate_violations(file, originals.get(file, ""), new)
    return out, patched
