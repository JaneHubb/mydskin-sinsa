"""Editor용 논문 기반 GEO 수정 기법 풀 및 사전 필터링(`select_candidate_techniques`).

`AutoGEO` · `AgentGEO` 계열 연구가 노출 개선을 보고한 수정 기법을 `cause_type`
(`geo_index`=구조·색인 / `content_gap`=내용·근거) 단위로 고정 목록으로 가진다. 일곱 기법은 모두 AgentGEO 의
수리 도구(repair tool)에 대응하고(`source` 가 도구 이름), 그중 일부는 AutoGEO 가 학습한 선호 규칙과도 겹친다
(`also`). 쿨다운(효과 없던 기법을 다음 주 후보에서 빼기)은 Globe 의 "해로운 행동은 비활성화" 생각을 빌렸다.
Globe 는 충분히 적용해 본 뒤에만 끄므로(5회 미만은 유지), 여기서도 한 번의 `flat`/`down` 으로는 빼지 않고
**그 기법을 쓴 최근 두 번이 모두 효과 없음**일 때만 뺀다(`technique_cooldowns`). 에디터(LLM)에게 매주 7개를 다
보여주면 매번 비슷한 기법을 골라 같은 각도가 반복되므로, 여기서 **결정적으로(LLM 없이)** 최대 3개 후보로 좁힌 뒤
에디터가 그중 1~2개만 고르게 한다.

필터 규칙
1. `cause_type` 이 같은 기법만 남긴다(`geo_index` / `content_gap`).
2. 이번 주 공략 카테고리의 질문 유형(`intent`)에 맞춰 우선순위를 매긴다.
   - `most_cited`(인용형: 가격·부작용처럼 정보 인용이 목표) → 원문에서 그대로 뽑아 쓸 수 있는 구조·직답 기법 먼저
   - `most_recommended`(추천형: 병원 추천이 목표) → 병원 고유명사·판단 기준을 세우는 기법 먼저
3. `Globe` 식 쿨다운: 그 기법을 쓴 **최근 두 사이클이 연속으로** `flat`/`down` 이면 후보에서 뺀다
   (`previous_cycle["cooldown_techniques"]`). 한 번의 `flat` 은 우연일 수 있어 빼지 않는다. 쿨다운은 최근
   `COOLDOWN_WINDOW` 사이클 안에 쓴 기법에만 걸리므로 시간이 지나면 다시 후보가 된다.
   전부 빠져 후보가 0개가 되면 1순위 1개만 남긴다(교착 방지).
"""
from __future__ import annotations

# 기법 풀 — 순서는 정의 순서(같은 순위면 이 순서를 따른다).
TECHNIQUES: tuple[dict, ...] = (
    # ---------------- geo_index: 구조·태그 보강 ----------------
    {"id": "question_driven_hierarchy", "cause_type": "geo_index", "name": "질문형 소제목 + 구조화 데이터",
     "source": "AgentGEO:structure_optimization", "also": "AutoGEO 규칙(제목·목록·표로 논리적 위계)",
     "when_to_use": "target_question을 그대로 쓴 h2/h3 소제목이 없거나, FAQPage·MedicalClinic JSON-LD가 비어 있을 때"},
    {"id": "data_serialization", "cause_type": "geo_index", "name": "데이터 직렬화(표·정의 목록)",
     "source": "AgentGEO:data_serialization", "also": "AutoGEO 규칙(직접 비교할 수 있는 표 구조)",
     "when_to_use": "진료시간·비교·시술 스펙이 줄글로만 흩어져 있어 표(th·caption)나 dl 목록으로 뽑아 쓸 수 없을 때"},
    {"id": "noise_isolation", "cause_type": "geo_index", "name": "노이즈 분리(정적 텍스트 노출)",
     "source": "AgentGEO:noise_isolation",
     "when_to_use": "핵심 정보가 이미지·배너·스크립트 안에만 있어 크롤러가 읽는 정적 HTML 텍스트에 없을 때"},
    # ---------------- content_gap: 의료 정보·근거 보강 ----------------
    {"id": "bluf", "cause_type": "content_gap", "name": "두괄식 직접 답변(BLUF)",
     "source": "AgentGEO:bluf_optimization", "also": "AutoGEO 규칙(핵심 결론을 문서 첫머리에)",
     "when_to_use": "섹션·문단이 배경 설명으로 시작해 target_question의 답이 뒤쪽에 묻혀 있을 때"},
    {"id": "entity_injection", "cause_type": "content_gap", "name": "고유명사·공식 출처 명시",
     "source": "AgentGEO:entity_injection", "also": "AutoGEO 규칙(이름·수치 같은 검증 가능한 구체 정보)",
     "when_to_use": "성분·장비·원장명·공식 채널이 '전문 장비' 같은 모호한 표현으로만 적혀 있을 때(검증 팩트 범위에서)"},
    {"id": "content_relocation", "cause_type": "content_gap", "name": "핵심 안내 상단 이동",
     "source": "AgentGEO:content_relocation",
     "when_to_use": "답에 필요한 안내·주의사항이 이미 페이지에 있으나 하단·구석(푸터·배너)에 묻혀 있을 때"},
    {"id": "intent_realignment", "cause_type": "content_gap", "name": "질문 의도 재정렬",
     "source": "AgentGEO:intent_realignment",
     "when_to_use": "홍보성 소개만 있고 target_question의 판단 기준(대상·기간·주의·비용 안내 방식)에 1:1로 답하는 문단이 없을 때"},
)

# 질문 유형별 우선순위(앞이 먼저). 없는 ID는 뒤로 밀린다.
INTENT_ORDER: dict[str, tuple[str, ...]] = {
    # 인용형: 원문에서 그대로 뽑아 인용할 수 있는 구조·직답이 먼저
    "most_cited": ("data_serialization", "question_driven_hierarchy", "noise_isolation",
                   "bluf", "entity_injection", "content_relocation", "intent_realignment"),
    # 추천형: '이 병원을 추천할 근거'(고유명사·판단 기준)가 먼저
    "most_recommended": ("entity_injection", "intent_realignment", "question_driven_hierarchy",
                         "bluf", "content_relocation", "data_serialization", "noise_isolation"),
}

COOLDOWN_EFFECTS = ("flat", "down")  # 효과가 없었거나 나빠진 사이클
COOLDOWN_STREAK = 2   # 그 기법을 쓴 최근 몇 번이 연속으로 효과 없어야 빼는가
COOLDOWN_WINDOW = 3   # 최근 몇 사이클 안에 쓴 기법에만 쿨다운을 건다(그보다 오래되면 다시 시도)
MAX_CANDIDATES = 3


def technique_cooldowns(records: list[dict] | None, streak: int = COOLDOWN_STREAK,
                        window: int = COOLDOWN_WINDOW) -> list[str]:
    """효과가 판정된 사이클 기록(오래된 것 → 최근)에서 이번 주 쉬게 할 기법 ID 목록을 낸다(LLM 없음).

    `records`: [{"effect": "up"|"flat"|"down", "applied_techniques": [id, ...]}, ...] — 표본이 없어 판정을
    못 한 사이클(`no_sample`)은 넣지 않는다.
    규칙: 그 기법을 쓴 **최근 `streak` 번이 모두** `flat`/`down` 이고, 마지막으로 쓴 것이 최근 `window`
    사이클 안일 때만 뺀다. 한 사이클에 기법을 1~2개 함께 쓰므로 효과는 함께 쓴 기법 모두에 같이 매겨진다
    (기법별 기여는 가를 수 없다) — 그래서 한 번의 결과로는 빼지 않는다.
    """
    recs = [r for r in records or [] if r.get("effect") in ("up", *COOLDOWN_EFFECTS)]
    uses: dict[str, list[tuple[int, str]]] = {}
    for i, r in enumerate(recs):
        for t in r.get("applied_techniques") or []:
            uses.setdefault(str(t), []).append((i, str(r["effect"])))
    out = []
    for tech, hist in uses.items():
        last = hist[-streak:]
        if (len(last) >= streak and all(e in COOLDOWN_EFFECTS for _, e in last)
                and hist[-1][0] >= len(recs) - window):
            out.append(tech)
    return sorted(out)


def technique_by_id(technique_id: str) -> dict | None:
    """기법 ID → 정의(보고서 표시용 이름 조회)."""
    return next((t for t in TECHNIQUES if t["id"] == technique_id), None)


def technique_label(technique_id: str) -> str:
    """보고서용 표기: `` `bluf` · 두괄식 직접 답변(BLUF) `` — 모르는 ID는 그대로."""
    t = technique_by_id(technique_id)
    return f"`{technique_id}` · {t['name']}" if t else f"`{technique_id}`"


def select_candidate_techniques(cause_type: str, intent: str | None,
                                previous_cycle: dict | None = None,
                                limit: int = MAX_CANDIDATES) -> list[dict]:
    """이번 주 에디터에게 보여줄 GEO 기법 후보(최대 `limit`개)를 LLM 없이 고른다.

    - `cause_type`(`geo_index`/`content_gap`) 이 같은 기법만 남긴다.
    - `intent`(most_cited/most_recommended) 우선순위로 정렬한다(모르는 값이면 정의 순서).
    - `previous_cycle["cooldown_techniques"]`(파이프라인이 `technique_cooldowns` 로 계산 — 그 기법을 쓴 최근
      두 사이클이 연속으로 효과 없음)에 있는 기법을 제외한다. 직전 한 번의 flat/down 만으로는 빼지 않는다.
      전부 제외되어 0개가 되면 1순위 1개만 남긴다(그 주에도 최소 한 가지는 시도).
    반환: `id` · `name` · `when_to_use` 만 담은 dict 목록.
    """
    pool = [t for t in TECHNIQUES if t["cause_type"] == cause_type]
    order = INTENT_ORDER.get(intent or "", ())
    ranked = sorted(pool, key=lambda t: order.index(t["id"]) if t["id"] in order else len(order))

    failed = {str(x) for x in ((previous_cycle or {}).get("cooldown_techniques") or [])}

    kept = [t for t in ranked if t["id"] not in failed]
    if not kept and ranked:  # 쿨다운으로 전부 빠지면 1순위 1개는 남긴다
        kept = ranked[:1]
    return [{"id": t["id"], "name": t["name"], "when_to_use": t["when_to_use"]} for t in kept[:limit]]
