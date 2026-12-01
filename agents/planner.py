"""플래너(Planner) — 주간 GEO 파이프라인의 Step 0·1. 파이프라인이 쓸 '이번 주 공략 카테고리·질문 1개'와,
에디터에게 줄 '원인 진단(순수 진단)'을 낸다.

4단계 선형 구조(Planner → [Web Searcher] → Editor → Verifier)의 앞 두 단계다.

0) `select_target_segment`: 성적표(`summary`)·질문별 성적(`question_stats`)·경쟁사 패턴·지난 사이클 기록·
   온보딩 감사(`audit_findings`)만으로 이번 주 공략 **카테고리 1개**와 그 안의 **공략 질문 1개**를 고른다.
   질문별 성적이 없으면 `queries.json` 의 그 (키워드, 카테고리) 첫 질문을 공략 질문으로 쓴다 — 질문은 항상 1개다.
   LLM 을 쓰지 않아 재현 가능하고 "왜 이 카테고리·질문인가"가 근거 문장으로 남는다.
   원인 유형(`cause_type`)도 Python 이 정한다. 플래너 전에는 수치만으로 **잠정값**을 정하고(`cause_type_of`) —
   인용률 0% 면 `geo_index`, 인용되는데 추천으로 이어지지 않으면 `content_gap`, 같은 대상이 2주 연속
   `flat`/`down` 이었으면 지난번과 반대쪽, 정본과 다른 사실 표기(온보딩 감사)는 `content_gap` 고정 —
   플래너가 격차를 낸 뒤에는 그 **유형 분포**로 최종값을 정한다(`resolve_cause_type`). 웹 서처를 돌릴지도
   격차로 정한다(`gaps_needing_facts` — `팩트 없음` 인 줄이 있을 때만).
1) `PlannerAgent`: **질문 분석·격차 분석** 두 필드만 낸다 — `question_analysis`(질문 의도 + 그 질문에 답하는 데
   필요한 핵심 요소를 비교 기준 체크리스트로 함께) · `gaps`(그 기준으로 경쟁 페이지와 우리 페이지를 비교해 빠진·부족한
   것, 묻혀 있거나 두루뭉술한 것 포함). 입력은 5종(공략 대상 · 1등 경쟁 페이지 1건 · 우리 페이지 · 지난 사이클 ·
   검증 팩트·감사)뿐이다. 원인 유형(`cause_type`)은 Python 이 정해 **파이프라인 상태**(`planner_state`)에 붙이고
   LLM 에는 출력을 요구하지 않는다. **어느 파일을 어떻게 고칠지는 에디터가 정한다** — 플래너는 수정 가능한 페이지를
   전부 보고 격차 줄에 해당 파일을 적을 뿐이고(그 파일들이 에디터 후보의 앞자리가 된다), 고칠 1개는 에디터가 고른다.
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
# 몇 주 연속 효과가 없어야 뒤집는가. 주 1회 표본으로는 한 번의 `flat`/`down` 이 우연인지 가릴 수 없다
# (세션 1건 차이로도 방향이 바뀐다) — 같은 대상이 2주 연속 효과 없을 때만 원인 유형을 바꾼다.
FLIP_STREAK = 2
CAUSE_TYPES = ("geo_index", "content_gap")

# 플래너가 격차 줄 앞에 붙이는 유형 표시(`agents/prompts/planner.md`) → 어느 쪽 수정인가.
# `[묻힘]` 은 이미 있는 내용을 위로 올리거나 첫 문장에 직답을 두는 일이라 내용 수정 쪽이다(구조 기법에는 없다).
STRUCTURE_TAGS = ("[구조]", "[읽히지 않음]")
CONTENT_TAGS = ("[없음]", "[묻힘]", "[두루뭉술]", "[초점 어긋남]", "[근거 약함]")
UNFIXABLE_TAG = "[수정 불가]"
# 새 사실이 있어야 메워지는 유형 — 줄 끝이 `팩트 없음` 이면 웹 서처가 찾을 대상이다.
FACT_NEEDING_TAGS = ("[없음]", "[두루뭉술]", "[근거 약함]")
NO_FACT_MARK = "팩트 없음"


def cause_type_of(target: dict | None, previous_cycle: dict | None = None,
                  audit_findings: list[dict] | None = None) -> str:
    """원인 유형(`geo_index` | `content_gap`)을 Python 으로 정한다(LLM 판단 없음·재현 가능).

    이 값은 플래너를 부르기 **전** 수치만으로 정한 **잠정값**이다. 플래너가 격차를 낸 뒤에는
    `resolve_cause_type` 이 격차 유형 분포로 최종값을 정한다(격차에 유형 표시가 없으면 이 잠정값을 그대로 쓴다).

    규칙
    1. 인용률 0% → `geo_index`(검색·색인·구조 문제), 인용률 > 0% → `content_gap`(추천·의료 답변 근거 내용 부족).
    2. 지난 사이클이 **같은 대상**(키워드·카테고리)이었고 **2주 연속**(`ineffective_streak >= 2`) 효과가
       `flat`/`down` 이면 지난번과 반대쪽으로 바꾼다 — 한 번의 `flat` 은 우연일 수 있어 뒤집지 않는다.
    3. 정본과 다른 사실 표기(온보딩 감사의 `site_fact_mismatch`)가 이번 공략 대상이면 내용 정정 문제라
       `content_gap` 으로 고정한다(구조를 손봐도 틀린 사실은 그대로 남는다).
    """
    t = target or {}
    ct = "geo_index" if float(t.get("citation_rate") or 0) == 0 else "content_gap"
    ct = _avoid_repeated_cause(ct, t, previous_cycle)

    cat = str(t.get("category") or "")
    if cat.startswith(FACT_CATEGORY_PREFIX) and _fact_finding(cat, audit_findings):
        ct = "content_gap"
    return ct


def _other(cause: str) -> str:
    return "content_gap" if cause == "geo_index" else "geo_index"


def _same_target(target: dict | None, previous_cycle: dict | None) -> bool:
    t, prev = target or {}, previous_cycle or {}
    return bool(prev) and (str(prev.get("keyword") or ""), str(prev.get("category") or "")) == \
        (str(t.get("keyword") or ""), str(t.get("category") or ""))


def repeated_failure(target: dict | None, previous_cycle: dict | None) -> bool:
    """같은 대상이 `FLIP_STREAK` 주 연속 효과 없음/하락이었는가(원인 유형을 바꿀 조건)."""
    prev = previous_cycle or {}
    return (_same_target(target, prev) and prev.get("effect") in FLIP_EFFECTS
            and int(prev.get("ineffective_streak") or 0) >= FLIP_STREAK)


def _avoid_repeated_cause(cause: str, target: dict | None, previous_cycle: dict | None) -> str:
    """연속 실패한 대상이면 **지난번에 쓴 원인 유형의 반대쪽**을 돌려준다(지난 유형을 모르면 `cause` 를 뒤집는다)."""
    if not repeated_failure(target, previous_cycle):
        return cause
    last = str((previous_cycle or {}).get("cause_type") or "")
    return _other(last) if last in CAUSE_TYPES else _other(cause)


def _tag_of(gap: str) -> str:
    """격차 한 줄의 유형 표시(`[묻힘]` 등). 표시가 없으면 빈 문자열."""
    g = str(gap or "").lstrip(" -•*")
    return next((t for t in (*STRUCTURE_TAGS, *CONTENT_TAGS, UNFIXABLE_TAG) if g.startswith(t)), "")


def gap_tag_counts(gaps: list[str] | None) -> dict[str, int]:
    """격차 유형 분포: 구조 수정(`structure`)·내용 수정(`content`)·고칠 수 없음(`unfixable`)·표시 없음(`untagged`)."""
    out = {"structure": 0, "content": 0, "unfixable": 0, "untagged": 0}
    for g in gaps or []:
        tag = _tag_of(g)
        key = ("structure" if tag in STRUCTURE_TAGS else "content" if tag in CONTENT_TAGS
               else "unfixable" if tag == UNFIXABLE_TAG else "untagged")
        out[key] += 1
    return out


def gaps_needing_facts(gaps: list[str] | None) -> list[str]:
    """새 사실이 있어야 메워지는 격차 줄 — 유형이 `[없음]`·`[두루뭉술]`·`[근거 약함]` 이고 `팩트 없음` 으로 끝난 것.

    웹 서처를 돌릴지의 기준이다: 이 목록이 비면 이미 가진 팩트·페이지 내용만으로 고칠 수 있다.
    """
    return [str(g) for g in gaps or [] if _tag_of(g) in FACT_NEEDING_TAGS and NO_FACT_MARK in str(g)]


def resolve_cause_type(target: dict | None, gaps: list[str] | None, previous_cycle: dict | None = None,
                       audit_findings: list[dict] | None = None) -> tuple[str, str]:
    """플래너가 낸 격차의 **유형 분포**로 최종 원인 유형을 정한다 — (cause_type, 판정 근거 문장). LLM 판단 없음.

    "인용률 0% = 구조 문제"는 수치만 보고 세운 가정이다. 인용이 안 되는 원인은 구조보다 내용(질문 의도와 어긋남,
    필요한 사실이 없음)인 경우가 더 많다고 보고돼 있어, 실제 격차가 어느 쪽인지 본 뒤에 수정 방향을 정한다.

    1. 정본과 다른 사실 표기(`사실 정합성(...)`)는 `content_gap` 고정.
    2. 내용 유형 격차와 구조 유형 격차의 수를 비교해 많은 쪽. 같거나 유형 표시가 하나도 없으면 수치 기준 잠정값
       (`target.cause_type` 또는 `cause_type_of`)을 쓴다. `[수정 불가]` 줄은 세지 않는다.
    3. 같은 대상이 2주 연속 효과가 없었고 그 결과가 지난번과 같은 유형이면 반대쪽으로 바꾼다.
    """
    t = target or {}
    prior = str(t.get("cause_type") or "")
    if prior not in CAUSE_TYPES:
        prior = cause_type_of(t, previous_cycle, audit_findings)
    cat = str(t.get("category") or "")
    if cat.startswith(FACT_CATEGORY_PREFIX) and _fact_finding(cat, audit_findings):
        return "content_gap", "정본과 다른 사실 표기를 바로잡는 내용 정정이라 content_gap 고정"

    n = gap_tag_counts(gaps)
    if n["structure"] == n["content"]:
        cause = prior
        basis = (f"격차에 유형 표시가 없어 수치 기준 잠정값({prior}) 유지" if not (n["structure"] or n["content"])
                 else f"격차 유형이 내용 {n['content']}건·구조 {n['structure']}건으로 같아 수치 기준 잠정값({prior}) 유지")
    else:
        cause = "geo_index" if n["structure"] > n["content"] else "content_gap"
        basis = f"격차 유형 내용 {n['content']}건·구조 {n['structure']}건"
        basis += f" → 수치 기준 잠정값({prior})과 달라 {cause}로 변경" if cause != prior else f" → {cause}"
    if repeated_failure(t, previous_cycle) and str((previous_cycle or {}).get("cause_type") or "") == cause:
        cause = _other(cause)
        basis += f" / 같은 대상이 {FLIP_STREAK}주 연속 효과가 없어 지난번과 반대쪽({cause})으로 변경"
    return cause, basis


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


def question_followups(queries: list | None, brand: str, keyword: str, category: str, question: str) -> list[str]:
    """`queries.json` 에서 그 공략 질문(`main`)에 딸린 **후속 질문**(최대 2개)을 찾는다 — 질문은 묶음으로 측정된다.

    수집기는 첫 질문과 후속 질문을 한 대화로 묻고(`collector/gpt_runner.py`), 성적도 그 대화 단위로 센다
    (`collector.storage.sessions` — 대화 중 한 번이라도 인용·추천되면 1). 그래서 진단도 첫 질문만이 아니라
    묶음 전체를 봐야 한다. 질문 목록에 없는 질문(목록이 바뀐 뒤의 옛 표본 등)이면 빈 목록.
    """
    want = str(question or "").strip()
    if not want:
        return []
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
                if str((q or {}).get("main") or "").strip() == want:
                    return [str(f).strip() for f in (q.get("followups") or []) if str(f).strip()][:2]
    return []


def recorded_followups(question_stats: list[dict] | None, keyword: str, category: str, question: str) -> list[str]:
    """그 공략 질문 뒤에 **실제로 이어 물은** 후속 질문(최대 2개) — 수집 기록(`storage.question_stats`)에서 온다.

    질문 목록은 매달 조금씩 바뀌는데 성적은 지난 대화로 쌓인다. 목록에서만 찾으면 문장이 바뀌거나 빠진 질문은
    후속 질문이 비어 첫 질문만 진단하게 된다 — 그래서 기록을 먼저 보고, 기록에 없을 때만 목록에서 찾는다.
    """
    want = str(question or "").strip()
    for q in question_stats or []:
        if (q.get("keyword"), q.get("category")) == (keyword, category) and str(q.get("question") or "").strip() == want:
            return [str(f).strip() for f in (q.get("followups") or []) if str(f).strip()][:2]
    return []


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
                   followups=(recorded_followups(question_stats, kw, cat, q["question"])
                              or question_followups(queries, brand or str(kw), kw, cat, q["question"])),
                   rationale=f"{rationale} / 이 카테고리에서 가장 약한 질문: \"{q['question']}\" "
                             f"(인용 {_pct(q['citation_rate'])}·추천 {_pct(q['recommendation_rate'])}·"
                             f"테스트 {q['n']}회){q_extra}",
                   goal=f"{kw} / {cat} 카테고리(인용률 {_pct(cit)}·추천률 {_pct(rec)})의 질문 "
                        f"\"{q['question']}\"에 바로 답하도록 이번 주 1순위로 공략")
        return out

    first = first_query(queries, brand or str(kw), kw, cat)
    if first:
        out.update(target_question=first,
                   followups=question_followups(queries, brand or str(kw), kw, cat, first),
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
