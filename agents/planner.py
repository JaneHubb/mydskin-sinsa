"""플래너(Planner) — 주간 GEO 파이프라인의 Step 0·1. 파이프라인이 쓸 '이번 주 공략 카테고리·질문'과,
에디터(Editor)가 그 파일 하나를 어떻게 고칠지 알려 줄 '원인 진단 + 수정 목표 1개'를 낸다.

4단계 선형 구조(Planner → [Web Searcher] → Editor → Verifier)의 앞 두 단계다.

0) `select_target_segment`: 성적표(`summary`)·질문별 성적(`question_stats`)·경쟁사 패턴·지난 사이클 기록·
   온보딩 감사(`audit_findings`)만으로 이번 주 공략 **카테고리 1개**와 그 안에서 **가장 약한 질문 1개**를
   고른다. LLM 을 쓰지 않아 재현 가능하고 "왜 이 카테고리인가"가 근거 문장으로 남는다.
1) `PlannerAgent`: 예전의 진단 LLM 호출과 오케스트레이터 플래닝을 **한 번의 호출**로 합쳤다.
   입력은 5종(공략 대상 · 1등 경쟁 페이지 1건 · 우리 페이지 · 지난 사이클 · 수정 가능 파일·팩트·감사)뿐이고,
   출력은 원인(`cause_type`·`diagnosis_summary`)과 수정 목표(`priority_targets` 1개: 파일·목표·허용 팩트·담당
   `html`/`content`)다. 성적표(`summary`)는 0단계 선정과 보고서 `## 1. 현재 성적표`에만 쓰고 LLM 에는 넘기지 않는다
   — 공략 대상(`target`)이 그 카테고리·질문의 `n`·인용률·추천률을 이미 담고 있어 중복이다.
"""
from __future__ import annotations

from .planner_analysis import _pct, classify_intent
from .base import BaseAgent
from .prechecks import is_editable, is_protected, norm_path
from .schemas import Plan, PlannerResult, PriorityTarget

# 사실 정합성(정본과 다른 표기) 후보의 카테고리 접두어 — 노출 지표가 아니라 온보딩 감사에서 나온 항목이다.
FACT_CATEGORY_PREFIX = "사실 정합성("

QUESTION_FIELDS = ("question", "n", "citation_rate", "recommendation_rate")
METRIC_FIELDS = ("n", "citation_rate", "recommendation_rate")


def planner_target(target: dict | None) -> dict:
    """플래너 LLM에 넘길 `target` — 노출 지표(`n`·`citation_rate`·`recommendation_rate`)를 **한 벌만** 담는다.

    `target_question`이 있으면 그 세 키에 **그 질문**의 성적을 담고, 같은 수치를 되풀이하던 `target_question_stats`
    중복 dict 는 뺀다. `target_question`이 없으면 카테고리 성적이 그대로 남는다.
    원본 `target`(`select_target_segment` 반환)은 그대로 두므로 보고서(`weekly_report_md`) 2-1 의 질문 수치와
    대시보드·에디터 입력은 바뀌지 않는다.
    """
    out = dict(target or {})
    qstats = out.pop("target_question_stats", None) or {}
    if out.get("target_question"):
        for k in METRIC_FIELDS:
            if qstats.get(k) is not None:
                out[k] = qstats[k]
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


def fact_candidates(audit_findings: list[dict] | None, brand: str) -> list[dict]:
    """온보딩 감사의 `site_fact_mismatch`(정본과 다른 사실 표기)를 후보 항목으로 바꾼다(LLM 미사용).

    노출 지표가 아니라 사실 정합성 문제라 인용률·추천률은 측정값이 아니며, 테스트 횟수 0회임을 summary에 밝힌다.
    """
    groups: dict[str, list[dict]] = {}
    for f in audit_findings or []:
        if f.get("check") == "site_fact_mismatch":
            groups.setdefault(f["detail"].split(" ", 1)[0].rstrip(":"), []).append(f)
    return [{"keyword": brand, "category": f"{FACT_CATEGORY_PREFIX}{key})", "citation_rate": 0.0,
             "recommendation_rate": 0.0, "n": 0, "fact": True,
             "competitor_gap_summary": "테스트 0회(노출 지표 없음, 수치 무의미). 온보딩 감사 결과: "
             + " / ".join(f"{x['file']}: {x['detail']}" for x in items)[:900]}
            for key, items in groups.items()]


def select_target_segment(summary: list[dict] | None = None, *, question_stats: list[dict] | None = None,
                          competitor_patterns: list[dict] | None = None, previous_cycles: list[dict] | None = None,
                          audit_findings: list[dict] | None = None, brand: str = "") -> dict | None:
    """이번 주에 공략할 **카테고리 1개**(keyword / category)를 고른다 — LLM 없이 성적표·지표·지난 사이클만 쓰는
    재현 가능한 규칙이다(추측 없이 근거가 남는다).

    우선순위:
    1. 정본과 다른 사실 표기(`사실 정합성(...)`, 온보딩 감사)는 노출 지표보다 먼저 고친다.
    2. 인용률 → 추천률이 낮은 카테고리부터(둘 다 0%처럼 동률이면 아래 규칙으로).
    3. 동률이면 ① 최근 사이클에서 공략한 적 없는 카테고리 ② 테스트 횟수(`n`)가 큰 카테고리 ③ 원래 순서.

    반환: keyword·category·비율·n·intent·rationale(고른 이유)·goal(플래너에게 줄 공략 목표).
    `question_stats`가 있으면 그 카테고리 안 가장 약한 질문 1개를 `target_question`·`target_question_stats`로 붙인다.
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
    q = _weakest_question(question_stats, kw, cat)  # 카테고리 안 '가장 약한 질문' 하나를 정조준
    if q:
        qstats = {k: q[k] for k in ("n", "citation_rate", "recommendation_rate")}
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


class PlannerAgent(BaseAgent):
    """Step 1: 원인 진단(`cause_type`)과 수정 목표(파일 1개)를 한 번에 내는 플래너."""

    name = "planner"
    prompt_file = "planner.md"
    schema = PlannerResult

    def run(self, *, target: dict, competitor_page: dict | None = None,
            own_pages: list[dict] | None = None, previous_cycle: dict | None = None,
            site_profile: dict | None = None, brand_facts: dict | None = None,
            audit_findings: list[dict] | None = None) -> PlannerResult:
        """5종 입력만 넘긴다(공략 대상·1등 경쟁 페이지 1건·우리 페이지·지난 사이클·수정 가능 파일·팩트·감사).

        성적표(`summary`)는 넘기지 않는다 — `target` 이 그 카테고리·질문의 지표를 이미 담고 있고, 성적표 전량은
        중복 입력이라 토큰만 늘린다(보고서 `## 1. 현재 성적표` 는 파이프라인이 `result["scorecard"]` 로 그린다).
        `target` 도 `planner_target()` 을 거쳐 지표를 한 벌만 남긴다(공략 질문이 있으면 그 질문의 성적).
        반환값은 코드로 다시 검증한다 — 수정 가능한 파일 1개만 남기고, `conflict: true` 팩트는 허용 목록에서 뺀다.
        """
        profile = site_profile or {}
        facts = list((brand_facts or {}).get("facts", []))
        payload = {
            "target": planner_target(target),  # 지표는 한 벌만(질문이 있으면 그 질문 성적) — 중복 성적표 없음
            "competitor_page": competitor_page or {},
            "own_pages": own_pages or [],
            "previous_cycle": previous_cycle,
            "editable_pages": profile.get("editable_pages", []) + profile.get("geo_files", [])
                              + profile.get("doc_files", []),
            "brand_facts": facts,
            "audit_findings": audit_findings or [],
        }
        res: PlannerResult = self._call(payload, history=None)  # 독립 단발 호출(이전 사이클 기억 없음)
        usable = {f["fact_id"] for f in facts if not f.get("conflict")}
        targets: list[PriorityTarget] = []
        for t in res.plan.priority_targets[:1]:  # 파일 1개 원칙 — 범위 밖 파일·미검증 팩트는 코드로 제거
            f = norm_path(t.file)
            if is_editable(f, profile) and not is_protected(f, profile):
                targets.append(PriorityTarget(
                    file=f, goal=t.goal,
                    allowed_fact_ids=[i for i in t.allowed_fact_ids if i in usable],
                    strategy_type=t.strategy_type,
                ))
        return PlannerResult(diagnosis=res.diagnosis, plan=Plan(priority_targets=targets))
