"""Raw JSON → 인용/추천/순위/언급/경쟁사 파싱 → SQLite + JSONL 적재."""
from __future__ import annotations

import json
import re
import unicodedata
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

from . import storage

_NUM = re.compile(r"^\s*(?:#{1,4}\s*)?(?:\*\*)?\d+[.)]\s+(.+)$")
_BUL = re.compile(r"^\s*[-*•]\s+(.+)$")
_SPLIT = re.compile(r"\s*[:：—–(（]|\s+-\s+|\n")


class _ListItems(HTMLParser):
    """최상위 <ol>/<ul>의 <li> 텍스트 수집(중첩 li는 부모에 합침)."""

    def __init__(self):
        super().__init__()
        self.ordered: list[str] = []
        self.unordered: list[str] = []
        self._lists: list[str] = []
        self._buf: list[str] | None = None

    def handle_starttag(self, tag, attrs):
        if tag in ("ol", "ul"):
            self._lists.append(tag)
        elif tag == "li" and len(self._lists) == 1 and self._buf is None:
            self._buf = []

    def handle_endtag(self, tag):
        if tag in ("ol", "ul") and self._lists:
            self._lists.pop()
        elif tag == "li" and len(self._lists) == 1 and self._buf is not None:
            text = "".join(self._buf).strip()
            (self.ordered if self._lists[0] == "ol" else self.unordered).append(text)
            self._buf = None

    def handle_data(self, data):
        if self._buf is not None:
            self._buf.append(data)


def list_items(answer_text: str, answer_html: str = "") -> list[str]:
    ordered, unordered = [], []
    if answer_html:
        p = _ListItems()
        p.feed(answer_html)
        ordered, unordered = p.ordered, p.unordered
    if ordered:
        return ordered
    lines = answer_text.splitlines()
    numbered = [m.group(1) for m in map(_NUM.match, lines) if m]
    if len(numbered) >= 2:
        return numbered
    if unordered:
        return unordered
    return [m.group(1) for m in map(_BUL.match, lines) if m]


def _name(item: str) -> str:
    return _SPLIT.split(item.replace("*", "").strip(), maxsplit=1)[0].strip()


def _domain(url: str) -> str:
    return urlsplit(url).netloc.lower().removeprefix("www.")


def _is_brand_url(url: str, brand_domains: list[str]) -> bool:
    """brand_domains 예: "re2omyd.com"(서브도메인 포함) 또는 "mydskin.co.kr/sinsa"(경로 한정).

    sinsa 표준 도메인은 mydskin.co.kr 이고, mydcompany.cafe24.com 은 같은 서버의 임시 도메인이다.
    예전 답변이 카페24 도메인을 인용해도 같은 브랜드 인용으로 집계하려면 두 도메인을 모두 넣아 둔다.
    """
    u = urlsplit(url)
    host = u.netloc.lower().removeprefix("www.")
    target = (host + u.path).rstrip("/") + "/"
    for d in brand_domains:
        d = re.sub(r"^https?://", "", d.lower()).removeprefix("www.").rstrip("/")
        if target.startswith(d + "/") or ("/" not in d and host.endswith("." + d)):
            return True
    return False


def _norm(s: str) -> str:
    """비교용 정규화: NFKC, 대소문자 무시, 공백 제거('MYD 피부과' = 'myd피부과', '마이디 피부과' = '마이디피부과')."""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", s)).casefold()


class BrandMatcher:
    """브랜드 언급 판정.
    - aliases: 하나라도 포함되면 같은 브랜드(공백·대소문자 무시).
    - all_of: 규칙마다 모든 단어가 같은 범위(답변 전체 또는 추천 목록 항목 1개) 안에 함께 있으면 같은 브랜드.
      예) ["신사", "안봉균"] → '신사역 안봉균 원장' 은 매칭, '안봉균' 단독은 매칭 안 됨.
    """

    def __init__(self, aliases: list[str], all_of: list[list[str]] | None = None):
        uniq = {_norm(a): a for a in aliases if a and a.strip()}
        self.aliases = sorted(uniq.items(), key=lambda kv: len(kv[0]), reverse=True)  # 긴(구체적) 별칭 우선 보고
        self.all_of = [[(_norm(t), t) for t in rule if t.strip()] for rule in (all_of or []) if rule]

    def match(self, text: str) -> str | None:
        """매칭되면 근거(별칭 원문 또는 '신사+안봉균'), 아니면 None."""
        n = _norm(text)
        for key, original in self.aliases:
            if key in n:
                return original
        for rule in self.all_of:
            if rule and all(key in n for key, _ in rule):
                return "+".join(original for _, original in rule)
        return None


def _matcher(brand_aliases, alias_all_of=None) -> BrandMatcher:
    return brand_aliases if isinstance(brand_aliases, BrandMatcher) else BrandMatcher(list(brand_aliases), alias_all_of)


def parse_turn(turn: dict, brand_aliases, brand_domains: list[str], alias_all_of: list[list[str]] | None = None) -> dict:
    """brand_aliases: 별칭 목록 또는 BrandMatcher."""
    m = _matcher(brand_aliases, alias_all_of)
    text = turn.get("answer_text", "")
    sources = turn.get("sources", [])
    brand_src = [s for s in sources if _is_brand_url(s["url"], brand_domains)]
    items = list_items(text, turn.get("answer_html", ""))
    item_hits = [m.match(it) for it in items]  # 순위는 추천 목록 항목 단위로 판정
    rank = next((i + 1 for i, h in enumerate(item_hits) if h), None)
    text_hit = m.match(text)                   # 언급은 답변 전체 단위로 판정
    competitors = []
    for it, hit in zip(items, item_hits):
        n = _name(it)
        if n and len(n) <= 30 and not hit and n not in competitors:
            competitors.append(n)
    return {
        "cited": int(bool(brand_src)),
        "cited_in_thinking": int(any(s.get("section") == "thinking" for s in brand_src)),
        "mentioned": int(rank is not None or text_hit is not None),
        "recommended": int(rank is not None),
        "rank": rank,
        "brand_match": item_hits[rank - 1] if rank else text_hit,  # 판정 근거(JSONL 감사용, DB 컬럼 아님)
        "competitors": competitors if rank is not None or len(items) >= 2 else [],
        "source_domains": sorted({_domain(s["url"]) for s in sources if s not in brand_src}),
        "suggested_followups": turn.get("suggested_followups", []),
    }


def parse_raw(raw: dict, brand_aliases, brand_domains: list[str], raw_path: str = "",
              alias_all_of: list[list[str]] | None = None) -> list[dict]:
    m = _matcher(brand_aliases, alias_all_of)
    rows = []
    for i, turn in enumerate(raw["turns"]):
        rows.append({
            "run_id": raw["run_id"], "turn_index": i, "ts": raw["ts"], "day": raw["ts"][:10], "brand": raw["brand"],
            "keyword": raw["keyword"], "category": raw["category"], "question": turn["question"],
            "is_followup": int(turn.get("is_followup", i > 0)), "raw_path": raw_path,
            **parse_turn(turn, m, brand_domains),
        })
    return rows


def ingest(raw_path: str | Path, db_path: str | Path, parsed_dir: str | Path,
           brand_aliases, brand_domains: list[str], alias_all_of: list[list[str]] | None = None) -> list[dict]:
    raw = json.loads(Path(raw_path).read_text(encoding="utf-8"))
    rows = parse_raw(raw, brand_aliases, brand_domains, str(raw_path), alias_all_of)
    conn = storage.connect(db_path)
    try:
        storage.insert_rows(conn, rows)
    finally:
        conn.close()
    out = Path(parsed_dir) / f"{raw['ts'][:10]}.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("a", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    return rows
