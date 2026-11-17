"""Raw JSON → 인용/추천/순위/언급/경쟁사 파싱 → SQLite + JSONL 적재."""
from __future__ import annotations

import json
import re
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
    if answer_html:
        p = _ListItems()
        p.feed(answer_html)
        if p.ordered or p.unordered:
            return p.ordered or p.unordered
    lines = answer_text.splitlines()
    numbered = [m.group(1) for m in map(_NUM.match, lines) if m]
    return numbered if len(numbered) >= 2 else [m.group(1) for m in map(_BUL.match, lines) if m]


def _name(item: str) -> str:
    return _SPLIT.split(item.replace("*", "").strip(), maxsplit=1)[0].strip()


def _domain(url: str) -> str:
    return urlsplit(url).netloc.lower().removeprefix("www.")


def _is_brand_url(url: str, brand_domains: list[str]) -> bool:
    """brand_domains 예: "re2omyd.com"(서브도메인 포함) 또는 "mydcompany.cafe24.com/sinsa"(경로 한정)."""
    u = urlsplit(url)
    host = u.netloc.lower().removeprefix("www.")
    target = (host + u.path).rstrip("/") + "/"
    for d in brand_domains:
        d = re.sub(r"^https?://", "", d.lower()).removeprefix("www.").rstrip("/")
        if target.startswith(d + "/") or ("/" not in d and host.endswith("." + d)):
            return True
    return False


def parse_turn(turn: dict, brand_aliases: list[str], brand_domains: list[str]) -> dict:
    text = turn.get("answer_text", "")
    low = text.casefold()
    aliases = [a.casefold() for a in brand_aliases]
    sources = turn.get("sources", [])
    brand_src = [s for s in sources if _is_brand_url(s["url"], brand_domains)]
    items = list_items(text, turn.get("answer_html", ""))
    rank = next((i + 1 for i, it in enumerate(items) if any(a in it.casefold() for a in aliases)), None)
    competitors = []
    for it in items:
        n = _name(it)
        if n and len(n) <= 30 and not any(a in it.casefold() for a in aliases) and n not in competitors:
            competitors.append(n)
    return {
        "cited": int(bool(brand_src)),
        "cited_in_thinking": int(any(s.get("section") == "thinking" for s in brand_src)),
        "mentioned": int(rank is not None or any(a in low for a in aliases)),
        "recommended": int(rank is not None),
        "rank": rank,
        "competitors": competitors if rank is not None or len(items) >= 2 else [],
        "source_domains": sorted({_domain(s["url"]) for s in sources if s not in brand_src}),
        "suggested_followups": turn.get("suggested_followups", []),
    }


def parse_raw(raw: dict, brand_aliases: list[str], brand_domains: list[str], raw_path: str = "") -> list[dict]:
    rows = []
    for i, turn in enumerate(raw["turns"]):
        rows.append({
            "run_id": raw["run_id"], "turn_index": i, "ts": raw["ts"], "day": raw["ts"][:10], "brand": raw["brand"],
            "keyword": raw["keyword"], "category": raw["category"], "question": turn["question"],
            "is_followup": int(turn.get("is_followup", i > 0)), "raw_path": raw_path,
            **parse_turn(turn, brand_aliases, brand_domains),
        })
    return rows


def ingest(raw_path: str | Path, db_path: str | Path, parsed_dir: str | Path,
           brand_aliases: list[str], brand_domains: list[str]) -> list[dict]:
    raw = json.loads(Path(raw_path).read_text(encoding="utf-8"))
    rows = parse_raw(raw, brand_aliases, brand_domains, str(raw_path))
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
