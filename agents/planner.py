"""플래너(Planner) — 주간 GEO 파이프라인의 Step 0·1. 파이프라인이 쓸 '이번 주 공략 카테고리·질문 1개'와,
에디터에게 줄 '원인 진단(순수 진단)'을 낸다.

4단계 선형 구조(Planner → [Web Searcher] → Editor → Verifier)의 앞 두 단계다.

0) `select_target_segment`: 성적표(`summary`)·질문별 성적(`question_stats`)·경쟁사 패턴·지난 사이클 기록·
   온보딩 감사(`audit_findings`)만으로 이번 주 공략 **카테고리 1개**와 그 안의 **공략 질문 1개**를 고른다.
   질문별 성적이 없으면 `queries.json` 의 그 (키워드, 카테고리) 첫 질문을 공략 질문으로 쓴다 — 질문은 항상 1개다.
   LLM 을 쓰지 않아 재현 가능하고 "왜 이 카테고리·질문인가"가 근거 문장으로 남는다.
   원인 유형(`cause_type`)도 Python 이 정한다(`cause_type_of`) — 인용률 0% 면 `geo_index`, 인용되는데 추천으로
   이어지지 않으면 `content_gap`, 같은 대상이 지난 사이클에 `flat`/`down` 이었으면 둘을 뒤집고, 정본과 다른
   사실 표기(온보딩 감사)는 내용 정정이므로 `content_gap` 으로 고정한다.
1) `PlannerAgent`: **질문 분석·격차 분석** 두 필드만 낸다 — `question_analysis`(질문 의도 + 그 질문에 답하는 데
   필요한 핵심 요소를 비교 기준 체크리스트로 함께) · `gaps`(그 기준으로 경쟁 페이지와 우리 페이지를 비교해 빠진·부족한
   것, 묻혀 있거나 두루뭉술한 것 포함). 입력은 5종(공략 대상 · 1등 경쟁 페이지 1건 · 우리 페이지 · 지난 사이클 ·
   검증 팩트·감사)뿐이다. 원인 유형(`cause_type`)은 Python 이 정해 **파이프라인 상태**(`planner_state`)에 붙이고
   LLM 에는 출력을 요구하지 않는다. **어느 파일을 어떻게 고칠지는 에디터가 정한다** — 플래너는 파일을 고르지 않는다.
   성적표(`summary`)는 0단계 선정과 보고서 `## 1. 현재 성적표`에만 쓰고 LLM 에는 넘기지 않는다 — 공략 대상(`target`)이
   그 카테고리·질문의 `n`·인용률·추천률을 이미 담고 있다.
"""
from __future__ import annotations

from .planner_analysis import _pct, classify_intent
from .base import BaseAgent
from .schemas import PlannerResult

# 사실 정합성(정본과 다른 표기) 후보의 카테고리 접두어 — 노출 지표가 아니라 온보딩 감사에서 나온 항목이다.
FACT_CATEGORY_PREFIX = "사실 정합성("

QUESTION_FIELDS = ("question", "n", "citation_rate", "recommendation_rate")
METRIC_FIELDS = ("n", "citation_rate", "recommendation_rate")
# 같은 대상이 효과 없음/하락이었던 사이클 — 같은 원인을 반복하지 않도록 원인 유형을 뒤집는 신호
FLIP_EFFECTS = ("flat", "down")


def cause_type_of(target: dict | None, previous_cycle: dict | None = None,
                  audit_findings: list[dict] | None = None) -> str:
    """원인 유형(`geo_index` | `content_gap`)을 Python 으로 정한다(LLM 판단 없음·재현 가능).

    규칙
    1. 인용률 0% → `geo_index`(검색·색인·구조 문제), 인용률 > 0% → `content_gap`(추천·의료 답변 근거 내용 부족).
    2. 지난 사이클이 **같은 대상**(키워드·카테고리)이었고 효과가 `flat`/`down` 이면 둘을 뒤집는다
       — 같은 원인을 두 주 연속 반복하지 않는다.
    3. 정본과 다른 사실 표기(온보딩 감사의 `site_fact_mismatch`)가 이번 공략 대상이면 내용 정정 문제라
       `content_gap` 으로 고정한다(구조를 손봐도 틀린 사실은 그대로 남는다).
    """
    t = target or {}
    ct = "geo_index" if float(t.get("citation_rate") or 0) == 0 else "content_gap"

    prev = previous_cycle or {}
    same = (str(prev.get("keyword") or ""), str(prev.get("category") or "")) == \
           (str(t.get("keyword") or ""), str(t.get("category") or ""))
    if same and prev.get("effect") in FLIP_EFFECTS:
        ct = "content_gap" if ct == "geo_index" else "geo_index"

    cat = str(t.get("category") or "")
    if cat.startswith(FACT_CATEGORY_PREFIX) and _fact_finding(cat, audit_findings):
        ct = "content_gap"
    return ct


def _fact_key(detail: str) -> str:
    """`hours.friday → 정본 …` 같은 감사 문장에서 항목 키만 뽑는다(카테고리 `사실 정합성(hours.friday)`)."""
    return str(detail or "").split(" ", 1)[0].rstrip(":")


def _fact_finding(category: str, audit_findings: list[dict] | None) -> bool:
    """이 사실 정합성 카테고리에 대응하는 `site_fact_mismatch` 감사 항목이 있는가(감사가 비면 카테고리만 신뢰)."""
    key = category.removeprefix(FACT_CATEGORY_PREFIX).rstrip(")")
    findings = audit_findings or []
    if not findings:
        return True
    return any(f.get("check") == "site_fact_mismatch" and _fact_key(f.get("detail")) == key for f in findings)


def planner_target(target: dict | None, *, previous_cycle: dict | None = None,
                   audit_findings: list[dict] | None = None) -> dict:
    """플래너 LLM에 넘길 `target` — 공략 질문 1개 + 그 지표 **한 벌** + Python 이 정한 `cause_type`.

    `target_question_stats`(질문 성적)가 있으면 `n`·`citation_rate`·`recommendation_rate` 를 그 질문 성적으로
    바꾸고 `metrics_scope` 를 `question` 으로, 질문 단위 표본이 아직 없으면 카테고리 성적을 그대로 두고
    `metrics_scope` 를 `category` 로 밝힌다(수치를 질문 성적으로 오해하지 않게 한다).
    `cause_type` 은 `cause_type_of` 가 정한 값을 그대로 담는다 — 플래너는 판정하지 않고 되돌려 쓴다.
    원본 `target`(`select_target_segment` 반환)은 그대로 두므로 보고서 2-1 의 질문 수치와 대시보드·실행 기록은
    바뀌지 않는다(플래너·에디터에는 이 함수의 결과를 넘긴다).
    """
    out = dict(target or {})
    qstats = out.pop("target_question_stats", None) or {}
    scoped = bool(out.get("target_question")) and all(qstats.get(k) is not None for k in METRIC_FIELDS)
    if scoped:
        for k in METRIC_FIELDS:
            out[k] = qstats[k]
    out["metrics_scope"] = "question" if scoped else "category"
    out["cause_type"] = cause_type_of(out, previous_cycle, audit_findings)
    return out


def _weakest_question(question_stats: list[dict] | None, keyword: str, category: str) -> dict | None:
    """그 (keyword, category) 안에서 가장 약한 질문 1개: 낮은 인용률 → 낮은 추천률 → 테스트 횟수 큰 순.

    `question_stats`(질문별 성적)가 없거나 그 카테고리의 질문이 없으면 None.
    """
    cands = [q for q in question_stats or []
             if (q.get("keyword"), q.get("category")) == (keyword, category) and str(q.get("question") or "").strip()]
    if not cands:
        return None
    best = min(cands, key=lambda q: (float(q.get("citation_rate") or 0), float(q.get("recommendation_rate") or 0),
                                     -int(q.get("n") or 0), str(q.get("question"))))
    return {k: best.get(k) for k in QUESTION_FIELDS}


def first_query(queries: list | None, brand: str, keyword: str, category: str) -> str:
    """`queries.json` 의 그 (브랜드, 키워드, 카테고리) **첫 질문** — 질문별 성적이 아직 없을 때의 공략 질문.

    질문 목록에 없는 카테고리(예: 사실 정합성)면 빈 문자열. `QuerySet` 모델·dict 어느 쪽도 받는다.
    """
    for raw in queries or []:
        qs = raw.model_dump() if hasattr(raw, "model_dump") else raw
        if not isinstance(qs, dict):
            continue
        if qs.get("brand") != brand or str(qs.get("keyword") or "").casefold() != keyword.casefold():
            continue
        for c in qs.get("categories") or []:
            if (c or {}).get("name") != category:
                continue
            for q in (c.get("queries") or []):
                main = str((q or {}).get("main") or "").strip()
                if main:
                    return main
    return ""


def fact_candidates(audit_findings: list[dict] | None, brand: str) -> list[dict]:
    """온보딩 감사의 `site_fact_mismatch`(정본과 다른 사실 표기)를 후보 항목으로 바꾼다(LLM 미사용).

    노출 지표가 아니라 사실 정합성 문제라 인용률·추천률은 측정값이 아니며, 테스트 횟수 0회임을 summary에 밝힌다.
    """
    groups: dict[str, list[dict]] = {}
    for f in audit_findings or []:
        if f.get("check") == "site_fact_mismatch":
            groups.setdefault(_fact_key(f.get("detail")), []).append(f)
    return [{"keyword": brand, "category": f"{FACT_CATEGORY_PREFIX}{key})", "citation_rate": 0.0,
             "recommendation_rate": 0.0, "n": 0, "fact": True,
             "competitor_gap_summary": "테스트 0회(노출 지표 없음, 수치 무의미). 온보딩 감사 결과: "
             + " / ".join(f"{x['file']}: {x['detail']}" for x in items)[:900]}
            for key, items in groups.items()]


def select_target_segment(summary: list[dict] | None = None, *, question_stats: list[dict] | None = None,
                          competitor_patterns: list[dict] | None = None, previous_cycles: list[dict] | None = None,
                          audit_findings: list[dict] | None = None, brand: str = "",
                          queries: list | None = None) -> dict | None:
    """이번 주에 공략할 **카테고리 1개**(keyword / category)를 고른다 — LLM 없이 성적표·지표·지난 사이클만 쓰는
    재현 가능한 규칙이다(추측 없이 근거가 남는다).

    우선순위:
    1. 정본과 다른 사실 표기(`사실 정합성(...)`, 온보딩 감사)는 노출 지표보다 먼저 고친다.
    2. 인용률 → 추천률이 낮은 카테고리부터(둘 다 0%처럼 동률이면 아래 규칙으로).
    3. 동률이면 ① 최근 사이클에서 공략한 적 없는 카테고리 ② 테스트 횟수(`n`)가 큰 카테고리 ③ 원래 순서.

    반환: keyword·category·비율·n·intent·rationale(고른 이유)·goal(이번 주 공략 목표 — 배포 커밋 메시지·대시보드용)와 **공략 질문 1개**
    (`target_question`, 있으면 그 질문의 성적 `target_question_stats`). 그 카테고리에 질문별 성적이 없으면
    `queries.json` 의 첫 질문을 쓴다 — 질문이 있는 한 공략 질문은 비지 않는다.
    """
    items = [{**{k: s.get(k) for k in ("keyword", "category", "citation_rate", "recommendation_rate", "n")}}
             for s in summary or []]
    items += fact_candidates(audit_findings, brand)
    if not items:
        return None
    rates = {(s.get("keyword"), s.get("category")): s for s in (summary or [])}
    pats = {(p.get("keyword"), p.get("category")): p for p in (competitor_patterns or [])}
    seen_at: dict[tuple[str, str], int] = {}  # 최근 공략 주: 1 = 직전 사이클
    for i, cyc in enumerate(previous_cycles or []):
        seen_at.setdefault((cyc.get("keyword"), cyc.get("category")), i + 1)

    def key_of(w: dict) -> tuple[str, str]:
        return (w.get("keyword") or "", w.get("category") or "")

    def is_fact(w: dict) -> bool:
        return str(w.get("category") or "").startswith(FACT_CATEGORY_PREFIX)

    def n_of(w: dict) -> int:
        return int((rates.get(key_of(w)) or {}).get("n") or w.get("n") or 0)

    ordered = sorted(enumerate(items), key=lambda p: (
        0 if is_fact(p[1]) else 1,
        float(p[1].get("citation_rate") or 0),
        float(p[1].get("recommendation_rate") or 0),
        seen_at.get(key_of(p[1]), 0),   # 0 = 공략한 적 없음 → 먼저
        -n_of(p[1]),
        p[0],
    ))
    idx, w = ordered[0]
    kw, cat = key_of(w)
    cit, rec = float(w.get("citation_rate") or 0), float(w.get("recommendation_rate") or 0)
    n = n_of(w)
    seg = rates.get((kw, cat))
    pattern = pats.get((kw, cat))
    intent, intent_basis = classify_intent(cat, seg, pattern)

    bits: list[str] = []
    if is_fact(w):
        bits.append("정본과 다른 사실 표기(온보딩 감사)라 노출 지표보다 먼저 고칠 문제")
    else:
        same = [x for x in items if float(x.get("citation_rate") or 0) == cit
                and float(x.get("recommendation_rate") or 0) == rec]
        if len(same) == len(items) and len(items) > 1:
            bits.append(f"테스트가 있는 {len(items)}개 카테고리가 모두 인용률 {_pct(cit)}·추천률 {_pct(rec)}로 동률")
        elif len(same) > 1:
            bits.append(f"최저 인용률 {_pct(cit)}·추천률 {_pct(rec)}(동률 {len(same)}개 카테고리)")
        else:
            bits.append(f"인용률 {_pct(cit)}·추천률 {_pct(rec)}로 가장 낮음")
        if seen_at.get((kw, cat)):
            bits.append(f"최근 {seen_at[(kw, cat)]}번째 전 사이클에서 공략한 카테고리라 다음 순위")
        elif previous_cycles:
            bits.append("최근 사이클에서 공략한 기록 없음")
        if n:
            bits.append(f"테스트 {n}회")
        ranked = (pattern or {}).get("top_competitors_ranked") or []
        if intent == "most_recommended" and ranked:
            top = ranked[0]
            bits.append(f"이 카테고리 1등 경쟁 병원 {top.get('clinic')}"
                        f"({top.get('count')}회 테스트·순위 점수 {top.get('score')}·평균 {top.get('avg_rank')}위)")
    rationale = " / ".join(bits)
    out = {"keyword": kw, "category": cat, "citation_rate": cit, "recommendation_rate": rec, "n": n,
           "intent": intent, "intent_basis": intent_basis, "rationale": rationale,
           "competitor_gap_summary": w.get("competitor_gap_summary") or "",
           "goal": f"{kw} / {cat} 카테고리(인용률 {_pct(cit)}·추천률 {_pct(rec)})를 이번 주 1순위로 공략"}

    # 카테고리 안 '가장 약한 질문' 하나를 정조준 — 없으면 질문 목록(queries.json)의 첫 질문을 쓴다(질문 1개 원칙)
    q = _weakest_question(question_stats, kw, cat)
    if q:
        qstats = {k: q[k] for k in METRIC_FIELDS}
        qpat = next((x for x in (pattern or {}).get("by_question") or []
                     if str(x.get("question") or "").strip() == q["question"]), None)
        ranked_q = (qpat or {}).get("top_competitors_ranked") or []
        q_extra = ""
        if intent == "most_recommended" and ranked_q:  # 그 질문에서 실제 1등인 경쟁 병원(카테고리 순위와 다를 수 있다)
            tq = ranked_q[0]
            q_extra = (f" / 이 질문 1등 경쟁 병원 {tq.get('clinic')}"
                       f"({tq.get('count')}회·순위 점수 {tq.get('score')}·평균 {tq.get('avg_rank')}위)")
        out.update(target_question=q["question"], target_question_stats=qstats,
                   rationale=f"{rationale} / 이 카테고리에서 가장 약한 질문: \"{q['question']}\" "
                             f"(인용 {_pct(q['citation_rate'])}·추천 {_pct(q['recommendation_rate'])}·"
                             f"테스트 {q['n']}회){q_extra}",
                   goal=f"{kw} / {cat} 카테고리(인용률 {_pct(cit)}·추천률 {_pct(rec)})의 질문 "
                        f"\"{q['question']}\"에 바로 답하도록 이번 주 1순위로 공략")
        return out

    first = first_query(queries, brand or str(kw), kw, cat)
    if first:
        out.update(target_question=first,
                   rationale=f"{rationale} / 이 카테고리의 공략 질문(질문별 성적은 아직 없어 목록 첫 질문): \"{first}\"",
                   goal=f"{kw} / {cat} 카테고리(인용률 {_pct(cit)}·추천률 {_pct(rec)})의 질문 "
                        f"\"{first}\"에 바로 답하도록 이번 주 1순위로 공략")
    return out


def planner_state(target: dict | None, planned: PlannerResult) -> dict:
    """실행 기록·보고서에 남길 플래너 상태: LLM 출력 2필드 + Python 이 정한 `cause_type`.

    `cause_type` 은 `planner_target()`(또는 파이프라인의 `target`)이 이미 담고 있는 Python 값이다 — LLM 에 다시
    묻지 않고 그대로 붙인다. 보고서 `2-1`·대시보드·다음 사이클이 `planner` 하나만 읽으면 되게 한다.
    """
    return {**planned.model_dump(), "cause_type": str((target or {}).get("cause_type") or "")}


class PlannerAgent(BaseAgent):
    """Step 1: 질문 분석·격차 분석 두 필드 — `cause_type` 은 Python 이 정해 파이프라인 상태에 붙인다."""

    name = "planner"
    prompt_file = "planner.md"
    schema = PlannerResult

    def run(self, *, target: dict, competitor_page: dict | None = None,
            own_pages: list[dict] | None = None, previous_cycle: dict | None = None,
            brand_facts: dict | None = None, audit_findings: list[dict] | None = None) -> PlannerResult:
        """5종 입력만 넘긴다(공략 대상·1등 경쟁 페이지 1건·우리 페이지·지난 사이클·검증 팩트·감사).

        성적표(`summary`)는 넘기지 않는다 — `target` 이 그 카테고리·질문의 지표를 이미 담고 있고, 성적표 전량은
        중복 입력이라 토큰만 늘린다(보고서 `## 1. 현재 성적표` 는 파이프라인이 `result["scorecard"]` 로 그린다).
        `target` 은 `planner_target()` 을 거쳐 지표를 한 벌만 남기고 `cause_type` 을 붙인다.
        파일 선택·편집 방식은 에디터 몫이라 여기서 다루지 않는다.
        반환은 정확히 2필드(`question_analysis`·`gaps`)다 — `cause_type` 은 `planner_state()` 가 파이프라인에서 붙인다.
        """
        payload = {
            "target": planner_target(target, previous_cycle=previous_cycle, audit_findings=audit_findings),
            "competitor_page": competitor_page or {},
            "own_pages": own_pages or [],
            "previous_cycle": previous_cycle,
            "brand_facts": list((brand_facts or {}).get("facts", [])),
            "audit_findings": audit_findings or [],
        }
        res: PlannerResult = self._call(payload, history=None)  # 독립 단발 호출(이전 사이클 기억 없음)
        return PlannerResult(question_analysis=str(res.question_analysis or "").strip(),
                             gaps=[str(g).strip() for g in res.gaps if str(g).strip()][:8])
