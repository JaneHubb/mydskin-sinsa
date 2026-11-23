"""SQLite 적재·집계(순수 Python)."""
from __future__ import annotations

import json
import re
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
        q, args = q + " WHERE ts >= ?", (since,)  # 'YYYY-MM-DD' 또는 ISO 시각 모두 사전순 비교로 동작
    out = []
    for r in conn.execute(q + " ORDER BY ts", args):
        d = dict(r)
        for c in _JSON_COLS:
            d[c] = json.loads(d[c])
        out.append(d)
    return out


def sessions(rows: list[dict]) -> list[dict]:
    """턴 행들을 대화 세션(run_id = 메인 질문 + 후속 질문 묶음) 단위로 묶는다.
    세션 지표는 '그 대화 중 한 번이라도' 인용/추천/언급됐는지, 순위는 그 대화의 최고 순위."""
    by: dict[str, list[dict]] = {}
    for r in sorted(rows, key=lambda r: (r["ts"], r["turn_index"])):
        by.setdefault(r["run_id"], []).append(r)
    out = []
    for rid, turns in by.items():
        main = next((t for t in turns if not t["is_followup"]), turns[0])
        ranks = [t["rank"] for t in turns if t["rank"]]
        out.append({
            "run_id": rid, "ts": turns[0]["ts"], "day": turns[0]["day"], "keyword": turns[0]["keyword"],
            "category": turns[0]["category"], "question": main["question"], "turns": len(turns),
            "cited": int(any(t["cited"] for t in turns)),
            "cited_in_thinking": int(any(t["cited_in_thinking"] for t in turns)),
            "recommended": int(any(t["recommended"] for t in turns)),
            "mentioned": int(any(t["mentioned"] for t in turns)),
            "rank": min(ranks) if ranks else None,
            # 같은 대화에서 여러 번 나온 경쟁사·출처는 1번만 센다
            "competitors": list(dict.fromkeys(c for t in turns for c in t["competitors"])),
            "source_domains": sorted({d for t in turns for d in t["source_domains"]}),
        })
    return out


def _rates(sess: list[dict]) -> dict:
    """비율의 분모는 대화 세션 수. turns는 참고용 원시 턴 수."""
    n = len(sess)
    return {"n": n, "turns": sum(s["turns"] for s in sess),
            **{k + "_rate": round(sum(s[c] for s in sess) / n, 4) if n else 0.0
               for k, c in (("citation", "cited"), ("recommendation", "recommended"), ("mention", "mentioned"))}}


def _group(sess: list[dict], key) -> dict:
    out: dict = {}
    for s in sess:
        out.setdefault(key(s), []).append(s)
    return out


def summarize(conn, since: str | None = None) -> tuple[list[dict], list[dict]]:
    """(keyword, category)별 세션 단위 지표와 경쟁사 노출 패턴. DiagnosisAgent 입력(대시보드와 같은 기준).
    수집이 빠진 날은 그냥 표본에서 빠질 뿐이며, 표본이 0이면 빈 목록을 돌려준다."""
    summary, patterns = [], []
    for (kw, cat), ss in _group(sessions(_rows(conn, since)), lambda s: (s["keyword"], s["category"])).items():
        summary.append({"keyword": kw, "category": cat, **_rates(ss)})
        patterns.append({
            "keyword": kw, "category": cat,
            "top_competitors": Counter(c for s in ss for c in s["competitors"]).most_common(5),
            "top_source_domains": Counter(d for s in ss for d in s["source_domains"]).most_common(5),
        })
    return summary, patterns


def window_info(conn, since: str | None, until: str | None = None) -> dict:
    """주간 분석 구간의 표본 현황(수집 공백 일수 포함)."""
    from datetime import date, timedelta

    rows = _rows(conn, since)
    ss = sessions(rows)
    days = sorted({s["day"] for s in ss})
    info = {"since": since, "sessions": len(ss), "turns": len(rows), "days_with_data": len(days), "missing_days": []}
    if since and until:
        d0, d1 = date.fromisoformat(since[:10]), date.fromisoformat(until[:10])
        info["missing_days"] = [str(d0 + timedelta(i)) for i in range((d1 - d0).days + 1)
                                if str(d0 + timedelta(i)) not in days]
    return info


def weekly_since(trace_dir, now, min_days: int = 7) -> str:
    """주간 분석 시작 시각: 최근 min_days일, 단 직전 주간 실행이 그보다 오래됐으면 그 이후 전부."""
    from datetime import datetime, timedelta
    from pathlib import Path

    start = now - timedelta(days=min_days)
    traces = sorted(Path(trace_dir).glob("cycle_*.json")) if trace_dir else []
    if traces:
        last = datetime.strptime(traces[-1].stem[6:], "%Y%m%d_%H%M%S").replace(tzinfo=now.tzinfo)
        start = min(start, last)
    return start.isoformat(timespec="seconds")


def load_rows(conn, since: str | None = None) -> list[dict]:
    return _rows(conn, since)


def dashboard_data(conn, since: str | None = None) -> dict:
    return dashboard_data_from_rows(_rows(conn, since))


_CLINIC_END = re.compile(r"^[가-힣A-Za-z0-9·&\s]{2,14}(피부과의원|피부과|의원|클리닉|성형외과)$")
_RANK_PREFIX = re.compile(r"^(\d+)\s*순위\s*")


def _clean_clinic_name(name: str) -> tuple[str, int | None] | None:
    raw = (name or "").strip()
    m = _RANK_PREFIX.match(raw)
    rank = int(m.group(1)) if m else None
    s = _RANK_PREFIX.sub("", raw)
    if not s or len(s) > 16 or s.count(" ") > 1 or re.match(r"^[A-Za-z]\s", s):
        return None
    if any(bad in s for bad in ("이유", "방법", "기준", "차이", "번호", "제품", "시술")):
        return None
    return (s, rank) if _CLINIC_END.match(s) else None


def dashboard_data_from_rows(rows: list[dict]) -> dict:
    """대시보드 집계. 비율은 대화 세션(메인+후속 묶음) 단위. DB의 턴 단위 원시 데이터는 그대로 둔다."""
    ss = sessions(rows)
    by_seg = _group(ss, lambda s: (s["keyword"], s["category"]))
    by_q = _group(ss, lambda s: (s["keyword"], s["category"], s["question"]))
    ranks = [s["rank"] for s in ss if s.get("rank")]
    overall = _rates(ss)
    overall["avg_rank"] = round(sum(ranks) / len(ranks), 1) if ranks else None
    comp_counts: Counter = Counter()
    comp_ranks: dict[str, list[int]] = {}
    for s in ss:
        for c in s["competitors"]:
            parsed = _clean_clinic_name(c)
            if parsed:
                cname, crank = parsed
                comp_counts[cname] += 1
                if crank is not None:
                    comp_ranks.setdefault(cname, []).append(crank)
    competitors = []
    for cname, cnt in comp_counts.most_common(10):
        rs = comp_ranks.get(cname, [])
        avg_r = round(sum(rs) / len(rs), 1) if rs else None
        label = f"{cname} (평균 {avg_r}위)" if avg_r is not None else cname
        competitors.append([label, cnt])
    return {
        "unit": "session",
        "overall": overall,
        "trend": [{"day": d, **_rates(x)} for d, x in sorted(_group(ss, lambda s: s["day"]).items())],
        "sessions": [
            {k: s[k] for k in ("day", "keyword", "category", "question", "cited", "recommended")}
            for s in ss
        ],
        "by_segment": sorted(({"keyword": kw, "category": cat, **_rates(x)} for (kw, cat), x in by_seg.items()),
                             key=lambda s: (s["keyword"], s["category"])),
        "by_question": sorted(
            ({"keyword": kw, "category": cat, "question": q, **_rates(x)} for (kw, cat, q), x in by_q.items()),
            key=lambda s: (s["keyword"], s["category"], s["question"]),
        ),
        "competitors": competitors,
        "recent": [{k: s[k] for k in ("ts", "keyword", "category", "question", "turns", "cited", "recommended", "rank")}
                   for s in ss[-30:][::-1]],
    }
