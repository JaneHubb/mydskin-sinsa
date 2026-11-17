"""SQLite 적재·집계(순수 Python)."""
from __future__ import annotations

import json
import sqlite3
from collections import Counter
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS results (
  run_id TEXT, turn_index INTEGER, ts TEXT, day TEXT, brand TEXT, keyword TEXT, category TEXT,
  question TEXT, is_followup INTEGER, cited INTEGER, cited_in_thinking INTEGER, mentioned INTEGER,
  recommended INTEGER, rank INTEGER, competitors TEXT, source_domains TEXT, suggested_followups TEXT, raw_path TEXT,
  PRIMARY KEY (run_id, turn_index)
)"""
_COLS = ["run_id", "turn_index", "ts", "day", "brand", "keyword", "category", "question", "is_followup", "cited",
         "cited_in_thinking", "mentioned", "recommended", "rank", "competitors", "source_domains",
         "suggested_followups", "raw_path"]
_JSON_COLS = ("competitors", "source_domains", "suggested_followups")


def connect(db_path: str | Path) -> sqlite3.Connection:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute(_SCHEMA)
    return conn


def insert_rows(conn, rows: list[dict]) -> None:
    vals = [[json.dumps(r[c], ensure_ascii=False) if c in _JSON_COLS else r[c] for c in _COLS] for r in rows]
    conn.executemany(f"INSERT OR REPLACE INTO results VALUES ({','.join('?' * len(_COLS))})", vals)
    conn.commit()


def _rows(conn, since: str | None) -> list[dict]:
    q, args = "SELECT * FROM results", ()
    if since:
        q, args = q + " WHERE day >= ?", (since,)
    out = []
    for r in conn.execute(q + " ORDER BY ts", args):
        d = dict(r)
        for c in _JSON_COLS:
            d[c] = json.loads(d[c])
        out.append(d)
    return out


def _rates(rows: list[dict]) -> dict:
    n = len(rows)
    return {"n": n, **{k + "_rate": round(sum(r[c] for r in rows) / n, 4) if n else 0.0
                       for k, c in (("citation", "cited"), ("recommendation", "recommended"), ("mention", "mentioned"))}}


def summarize(conn, since: str | None = None) -> tuple[list[dict], list[dict]]:
    """(keyword, category)별 지표 요약과 경쟁사 노출 패턴. DiagnosisAgent 입력."""
    groups: dict[tuple, list[dict]] = {}
    for r in _rows(conn, since):
        groups.setdefault((r["keyword"], r["category"]), []).append(r)
    summary, patterns = [], []
    for (kw, cat), rows in groups.items():
        summary.append({"keyword": kw, "category": cat, **_rates(rows)})
        patterns.append({
            "keyword": kw, "category": cat,
            "top_competitors": Counter(c for r in rows for c in r["competitors"]).most_common(5),
            "top_source_domains": Counter(d for r in rows for d in r["source_domains"]).most_common(5),
        })
    return summary, patterns


def load_rows(conn, since: str | None = None) -> list[dict]:
    return _rows(conn, since)


def dashboard_data(conn, since: str | None = None) -> dict:
    return dashboard_data_from_rows(_rows(conn, since))


def dashboard_data_from_rows(rows: list[dict]) -> dict:
    rows = sorted(rows, key=lambda r: r["ts"])
    days: dict[str, list[dict]] = {}
    for r in rows:
        days.setdefault(r["day"], []).append(r)
    groups: dict[tuple, list[dict]] = {}
    for r in rows:
        groups.setdefault((r["keyword"], r["category"]), []).append(r)
    summary = [{"keyword": kw, "category": cat, **_rates(rs)} for (kw, cat), rs in groups.items()]
    return {
        "overall": _rates(rows),
        "trend": [{"day": d, **_rates(rs)} for d, rs in sorted(days.items())],
        "by_segment": sorted(summary, key=lambda s: (s["keyword"], s["category"])),
        "competitors": Counter(c for r in rows for c in r["competitors"]).most_common(10),
        "recent": [{k: r[k] for k in ("ts", "keyword", "category", "question", "cited", "recommended", "rank", "mentioned")}
                   for r in rows[-30:][::-1]],
    }
