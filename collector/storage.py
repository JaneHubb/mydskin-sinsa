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


def is_brand_url(url: str, brand_domains: list[str] | None) -> bool:
    """우리 사이트 URL 판정. brand_domains 예: "re2omyd.com"(서브도메인 포함), "mydskin.co.kr/sinsa"(경로 한정).
    파서(collector/parser.py)와 인용 URL 집계가 같은 기준을 쓰도록 여기 한 곳에 둔다."""
    from urllib.parse import urlsplit

    u = urlsplit(url)
    host = u.netloc.lower().removeprefix("www.")
    target = (host + u.path).rstrip("/") + "/"
    for d in brand_domains or []:
        d = re.sub(r"^https?://", "", (d or "").lower()).removeprefix("www.").rstrip("/")
        if d and (target.startswith(d + "/") or ("/" not in d and host.endswith("." + d))):
            return True
    return False


def _domain(url: str) -> str:
    from urllib.parse import urlsplit

    return urlsplit(url).netloc.lower().removeprefix("www.")


_RAW_CACHE: dict[tuple[str, float, int], list[dict]] = {}
_RAW_CACHE_MAX = 400


def _turn_sources(raw_path: str) -> list[dict]:
    """Raw JSON 한 파일의 턴별 인용 출처(URL·제목·구간·질문). 파일이 없거나 깨졌으면 빈 목록.

    같은 run_id는 여러 턴 행이 같은 파일을 가리키므로 (경로, mtime, 크기) 단위로 한 번만 읽는다."""
    if not raw_path:
        return []
    try:
        st = Path(raw_path).stat()
    except OSError:
        return []  # 보관 기간이 지나 지워진 Raw JSON — 수집 공백으로 취급하고 넘어간다
    key = (str(raw_path), st.st_mtime, st.st_size)
    if key in _RAW_CACHE:
        return _RAW_CACHE[key]
    out: list[dict] = []
    try:
        raw = json.loads(Path(raw_path).read_text(encoding="utf-8"))
        for turn in raw.get("turns") or []:
            q = turn.get("question") or ""
            for s in turn.get("sources") or []:
                url = (s.get("url") or "").strip()
                if url.startswith("http"):
                    out.append({"url": url, "title": (s.get("title") or "").strip(),
                                "section": (s.get("section") or "").strip(), "question": q})
    except (OSError, ValueError):
        out = []
    if len(_RAW_CACHE) >= _RAW_CACHE_MAX:
        _RAW_CACHE.clear()
    _RAW_CACHE[key] = out
    return out


def cited_urls_by_segment(rows: list[dict], brand_domains: list[str] | None = None,
                          max_urls: int = 8) -> dict[tuple[str, str], list[dict]]:
    """(keyword, category)별로 AI가 실제로 인용한 URL을 세션 수 기준으로 집계한다.

    DB에는 도메인만 남으므로 원문 URL은 raw_path JSON에서 읽는다. 각 항목:
    url, domain, title, count(그 URL을 인용한 대화 세션 수), sections(citation/thinking 횟수),
    questions(그 URL이 인용된 질문 최대 3개), own(우리 사이트 여부).
    """
    agg: dict[tuple[str, str], dict[str, dict]] = {}
    seen: dict[tuple[str, str], set[tuple[str, str]]] = {}
    for r in rows:
        seg = (r.get("keyword") or "", r.get("category") or "")
        sources = _turn_sources(r.get("raw_path") or "")
        if not sources:
            continue
        bucket = agg.setdefault(seg, {})
        used = seen.setdefault(seg, set())
        for s in sources:
            url = s["url"]
            item = bucket.setdefault(url, {"url": url, "domain": _domain(url), "title": s["title"],
                                           "count": 0, "sections": {}, "questions": [],
                                           "own": is_brand_url(url, brand_domains)})
            if not item["title"] and s["title"]:
                item["title"] = s["title"]
            if s["section"]:
                item["sections"][s["section"]] = item["sections"].get(s["section"], 0) + 1
            if (r.get("run_id"), url) not in used:  # 대화 세션 1회만 센다
                used.add((r.get("run_id"), url))
                item["count"] += 1
            q = s["question"]
            if q and q not in item["questions"] and len(item["questions"]) < 3:
                item["questions"].append(q)
    return {seg: sorted(items.values(), key=lambda u: (-u["count"], u["url"]))[:max_urls]
            for seg, items in agg.items()}


def cited_urls_by_question(rows: list[dict], brand_domains: list[str] | None = None,
                           max_urls: int = 8) -> dict[tuple[str, str, str], list[dict]]:
    """(keyword, category, **question**)별로 그 질문의 답변이 실제로 인용한 URL을 집계한다.

    같은 카테고리라도 질문마다 인용되는 페이지가 다르므로(가격 질문→가격표, 부작용 질문→논문),
    공략 질문 하나의 1등 인용 페이지를 고를 수 있게 질문 단위로 따로 센다.
    각 출처는 그 출처가 달린 턴의 질문에 귀속시키고(원문 JSON의 turn.question), 대화 세션 1회만 센다.
    반환 항목은 `cited_urls_by_segment` 와 같다: url·domain·title·count·sections·questions·own.
    """
    meta: dict[str, tuple[str, str, str]] = {}  # raw_path → (keyword, category, run_id)
    for r in rows:
        rp = r.get("raw_path") or ""
        if rp and rp not in meta:
            meta[rp] = (r.get("keyword") or "", r.get("category") or "", r.get("run_id"))
    agg: dict[tuple[str, str, str], dict[str, dict]] = {}
    seen: dict[tuple[str, str, str], set[tuple[str, str]]] = {}
    for rp, (kw, cat, rid) in meta.items():
        for s in _turn_sources(rp):
            q = (s.get("question") or "").strip()
            if not q:
                continue
            seg = (kw, cat, q)
            url = s["url"]
            bucket = agg.setdefault(seg, {})
            item = bucket.setdefault(url, {"url": url, "domain": _domain(url), "title": s["title"],
                                           "count": 0, "sections": {}, "questions": [q],
                                           "own": is_brand_url(url, brand_domains)})
            if not item["title"] and s["title"]:
                item["title"] = s["title"]
            if s["section"]:
                item["sections"][s["section"]] = item["sections"].get(s["section"], 0) + 1
            used = seen.setdefault(seg, set())
            if (rid, url) not in used:
                used.add((rid, url))
                item["count"] += 1
    return {seg: sorted(items.values(), key=lambda u: (-u["count"], u["url"]))[:max_urls]
            for seg, items in agg.items()}


def top_suggested_followups(conn, since: str | None = None, keyword: str | None = None,
                            limit: int = 20) -> list[dict]:
    """수집 구간의 ChatGPT 후속 질문 제안(suggested_followups) 빈도 상위 목록.

    월간 질문 탐색(discover)이 "사람들이 실제로 이어서 묻는 질문"을 입력으로 받기 위한 집계다.
    DB·테이블이 아직 없으면(첫 달 수집 전) 예외 대신 빈 목록을 돌려준다.
    각 항목: question, count(등장 턴 수), sessions(등장 대화 세션 수), keyword, category(가장 많이 나온 구간).
    """
    q = "SELECT run_id, keyword, category, suggested_followups FROM results"
    args: tuple = ()
    if since:
        q, args = q + " WHERE ts >= ?", (since,)
    try:
        rows = list(conn.execute(q, args))
    except sqlite3.Error:
        return []  # geo.db 가 없거나 스키마가 아직 없다 → 후속 질문 입력 없이 진행
    text_count: Counter = Counter()
    sessions: dict[str, set] = {}
    segments: dict[str, Counter] = {}
    for r in rows:
        if keyword and str(r["keyword"] or "").casefold() != keyword.casefold():
            continue
        try:
            items = json.loads(r["suggested_followups"] or "[]")
        except (TypeError, ValueError):
            continue
        if not isinstance(items, list):
            continue
        seg = f"{r['keyword'] or ''} / {r['category'] or ''}".strip(" /")
        for it in items:
            text = re.sub(r"\s+", " ", str(it or "")).strip()
            if not text:
                continue
            text_count[text] += 1
            sessions.setdefault(text, set()).add(r["run_id"])
            segments.setdefault(text, Counter())[seg] += 1
    out = []
    for text in sorted(text_count, key=lambda t: (-text_count[t], -len(sessions[t]), t))[:limit]:
        seg = segments[text].most_common(1)[0][0] if segments.get(text) else ""
        kw, _, cat = seg.partition(" / ")
        out.append({"question": text, "count": text_count[text], "sessions": len(sessions[text]),
                    "keyword": kw, "category": cat})
    return out


def rank_points(rank: int | None) -> int:
    """추천 순위 1개를 점수로: 1위 3점, 2위 2점, 3위 이하 1점(max(4 - 순위, 1)).

    순위를 모르면(목록 파싱 실패 등) 1점으로 센다. 순위 가중 집계는 이 함수 한 곳만 쓴다.
    """
    if not rank or rank < 1:
        return 1
    return max(4 - int(rank), 1)


def _rank_competitors(rows: list[dict], key, top: int) -> dict[tuple, list[dict]]:
    """행들을 `key(row)` 단위로 묶어 경쟁사 순위 가중 집계를 낸다(카테고리·질문 공용).

    competitors 는 답변의 추천 목록 순서(1번째가 1위)로 저장되고, 우리 브랜드 항목은 이미 빠져 있다.
    대화 세션마다 그 병원의 **가장 좋은 순위**를 잡아 1위 3점·2위 2점·3위 이하 1점으로 더한다.
    count 는 등장한 대화 세션 수, score 는 순위 가중 점수, avg_rank 는 세션 평균 순위다.
    정렬: 점수 → 등장 세션 수 → 이름(같은 이름이 여러 번 나와도 세션당 1번만 센다 — 'n'과 같은 분모).
    """
    best: dict[tuple, dict[str, dict[str, int]]] = {}
    for r in sorted(rows, key=lambda r: (r["ts"], r["turn_index"])):
        seg = key(r)
        if seg is None:
            continue
        sess = best.setdefault(seg, {})
        per_turn = sess.setdefault(r["run_id"], {})
        for i, raw in enumerate(r.get("competitors") or [], start=1):
            name = str(raw or "").strip()
            if name and (name not in per_turn or i < per_turn[name]):
                per_turn[name] = i
    out: dict[tuple, list[dict]] = {}
    for seg, by_session in best.items():
        agg: dict[str, dict] = {}
        for ranks in by_session.values():
            for name, rank in ranks.items():
                a = agg.setdefault(name, {"clinic": name, "count": 0, "score": 0, "ranks": []})
                a["count"] += 1
                a["score"] += rank_points(rank)
                a["ranks"].append(rank)
        ranked = sorted(agg.values(), key=lambda a: (-a["score"], -a["count"], a["clinic"]))[:top]
        out[seg] = [{"clinic": a["clinic"], "count": a["count"], "score": a["score"],
                     "avg_rank": round(sum(a["ranks"]) / len(a["ranks"]), 2)} for a in ranked]
    return out


def competitor_ranking(rows: list[dict], top: int = 5) -> dict[tuple[str, str], list[dict]]:
    """(keyword, category)별 경쟁사 순위 가중 집계(`_rank_competitors` 참고)."""
    return _rank_competitors(rows, lambda r: (r.get("keyword") or "", r.get("category") or ""), top)


def competitor_ranking_by_question(rows: list[dict], top: int = 5) -> dict[tuple[str, str, str], list[dict]]:
    """(keyword, category, **question**)별 경쟁사 순위 가중 집계.

    같은 카테고리라도 질문이 다르면 추천되는 병원이 다르므로, 공략 질문 하나의 1등 경쟁 병원을
    카테고리 전체 순위와 섞지 않고 따로 낸다. 질문이 빈 행은 넣지 않는다.
    """
    def key(r):
        q = str(r.get("question") or "").strip()
        return (r.get("keyword") or "", r.get("category") or "", q) if q else None

    return _rank_competitors(rows, key, top)


def summarize(conn, since: str | None = None,
              brand_domains: list[str] | None = None) -> tuple[list[dict], list[dict]]:
    """(keyword, category)별 테스트 횟수 단위 지표와 경쟁사 노출 패턴. 플래너(Planner) 입력(대시보드와 같은 기준).
    수집이 빠진 날은 그냥 표본에서 빠질 뿐이며, 표본이 0이면 빈 목록을 돌려준다.
    top_competitors 는 기존 계약대로 [(병원, 세션 수), ...] 이지만 **순위 가중 점수 순**으로 정렬하고,
    top_competitors_ranked 에 score(1위 3점·2위 2점·3위 이하 1점 합)와 avg_rank(세션 평균 순위)를 함께 준다.
    top_source_urls(raw_path 원문 기준 실제 인용 URL)는 세션 수 순이며, brand_domains 를 주면 own=True 로 표시한다.
    `by_question` 은 같은 집계를 **공략 질문 단위**로 한 번 더 낸다(질문마다 1등 페이지·1등 추천 병원이 다르다).
    """
    rows = _rows(conn, since)
    urls = cited_urls_by_segment(rows, brand_domains=brand_domains)
    ranked = competitor_ranking(rows)
    q_urls = cited_urls_by_question(rows, brand_domains=brand_domains)
    q_ranked = competitor_ranking_by_question(rows)
    # 카테고리별로 등장한 질문 목록(질문 단위 URL·추천 집계의 키에서 모은다 — 후속 질문 턴도 포함)
    q_by_seg: dict[tuple[str, str], set[str]] = {}
    for q_kw, q_cat, q in list(q_urls) + list(q_ranked):
        q_by_seg.setdefault((q_kw, q_cat), set()).add(q)
    summary, patterns = [], []
    for (kw, cat), ss in _group(sessions(rows), lambda s: (s["keyword"], s["category"])).items():
        summary.append({"keyword": kw, "category": cat, **_rates(ss)})
        top = ranked.get((kw, cat), [])
        questions = {q for q in (str(s.get("question") or "").strip() for s in ss) if q}
        questions |= q_by_seg.get((kw, cat), set())
        by_question = []
        for q in sorted(questions):
            by_question.append({
                "question": q,
                "n": sum(1 for s in ss if str(s.get("question") or "").strip() == q),
                "top_competitors": [(c["clinic"], c["count"]) for c in q_ranked.get((kw, cat, q), [])],
                "top_competitors_ranked": q_ranked.get((kw, cat, q), []),
                "top_source_urls": q_urls.get((kw, cat, q), [])[:5],
            })
        patterns.append({
            "keyword": kw, "category": cat,
            "top_competitors": [(c["clinic"], c["count"]) for c in top],
            "top_competitors_ranked": top,
            "top_source_domains": Counter(d for s in ss for d in s["source_domains"]).most_common(5),
            "top_source_urls": urls.get((kw, cat), [])[:5],
            "by_question": by_question,
        })
    return summary, patterns


def question_stats(conn, since: str | None = None) -> list[dict]:
    """(keyword, category) 안 **질문별** 성적 — 주간 진단이 '가장 약한 질문' 하나를 정조준하게 하는 입력.

    단위는 `summarize`와 같은 대화 세션이다. 각 항목: keyword, category, question, n,
    citation_rate, recommendation_rate, followups. 정렬: keyword → category → question(수치 없이 재현 가능).

    `followups` 는 그 첫 질문 뒤에 **실제로 이어 물은** 후속 질문(최대 2개)이다. 질문 목록(`queries.json`)은
    매달 바뀌지만 성적은 지난 대화로 쌓이므로, 진단이 볼 질문 묶음은 목록이 아니라 수집 기록에서 가져온다.
    대화마다 후속 질문이 다르면 가장 자주 쓰인 조합을, 횟수가 같으면 가장 최근 조합을 쓴다.
    """
    rows = _rows(conn, since)
    asked: dict[str, list[str]] = {}  # run_id → 그 대화의 후속 질문(물은 순서)
    for r in sorted(rows, key=lambda r: (r["ts"], r["turn_index"])):
        if r.get("is_followup") and str(r.get("question") or "").strip():
            asked.setdefault(r["run_id"], []).append(str(r["question"]).strip())
    out = []
    for (kw, cat, q), ss in _group(sessions(rows), lambda s: (s["keyword"], s["category"], s["question"])).items():
        if not (q or "").strip():
            continue
        r = _rates(ss)
        combos: dict[tuple, list] = {}  # 후속 질문 조합 → [쓰인 횟수, 마지막으로 쓰인 시각]
        for s in ss:
            combo = tuple(asked.get(s["run_id"], [])[:2])
            if combo:
                seen = combos.setdefault(combo, [0, ""])
                seen[0] += 1
                seen[1] = max(seen[1], str(s.get("ts") or ""))
        best = max(combos, key=lambda c: (combos[c][0], combos[c][1], c)) if combos else ()
        out.append({"keyword": kw, "category": cat, "question": q, "n": r["n"],
                    "citation_rate": r["citation_rate"], "recommendation_rate": r["recommendation_rate"],
                    "followups": list(best)})
    return sorted(out, key=lambda s: (s["keyword"], s["category"], s["question"]))


def window_info(conn, since: str | None, until: str | None = None) -> dict:
    """주간 분석 범위의 테스트 현황(수집 공백 일수 포함)."""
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
    # 대화 세션마다 그 병원의 가장 좋은 추천 순위(목록 순서, 없으면 'N순위' 표기)
    best_rank: dict[str, dict[str, int]] = {}
    for r in sorted(rows, key=lambda r: (r["ts"], r["turn_index"])):
        per = best_rank.setdefault(r["run_id"], {})
        for i, c in enumerate(r.get("competitors") or [], start=1):
            parsed = _clean_clinic_name(c)
            if not parsed:
                continue
            cname, crank = parsed
            rk = crank if crank is not None else i
            if cname not in per or rk < per[cname]:
                per[cname] = rk
    comp_counts: Counter = Counter()
    comp_ranks: dict[str, list[int]] = {}     # 이름에 붙은 'N순위' 표기에서 읽은 순위(라벨용)
    comp_scores: dict[str, int] = {}          # 세션별 최고 순위(추천 목록 순서)를 가중한 점수 — 정렬용
    for s in ss:
        per = best_rank.get(s["run_id"], {})
        for c in s["competitors"]:
            parsed = _clean_clinic_name(c)
            if parsed:
                cname, crank = parsed
                comp_counts[cname] += 1
                if crank is not None:
                    comp_ranks.setdefault(cname, []).append(crank)
                rk = crank if crank is not None else per.get(cname)
                if rk is not None:
                    comp_scores[cname] = comp_scores.get(cname, 0) + rank_points(rk)
    competitors = []
    for cname in sorted(comp_counts, key=lambda c: (-comp_scores.get(c, 0), -comp_counts[c], c))[:10]:
        rs = comp_ranks.get(cname, [])
        avg_r = round(sum(rs) / len(rs), 1) if rs else None
        label = f"{cname} (평균 {avg_r}위)" if avg_r is not None else cname
        competitors.append([label, comp_counts[cname]])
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
