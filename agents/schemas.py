"""에이전트 간 통신 스키마(고정). 모든 에이전트 출력은 여기 모델로 검증된다."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# 1. QueryDiscoveryAgent
class Query(_Strict):
    main: str
    followups: list[str]

    @field_validator("followups")
    @classmethod
    def _max_two(cls, v: list[str]) -> list[str]:
        return v[:2]  # 후속 질문 최대 2개


class Category(_Strict):
    name: str
    queries: list[Query]


class QuerySet(_Strict):
    brand: str
    keyword: str
    categories: list[Category]


class ProposedQuery(Query):
    """질문 탐색 단계에서만 쓰는 확장: 이 질문이 대응하는 기존 질문 문장(없으면 "").
    같은 의도면 문구를 그대로 유지해야 대시보드 시계열 비교가 끊기지 않는다."""

    existing_ref: str = ""


class ProposedCategory(_Strict):
    name: str
    queries: list[ProposedQuery]


class CheckedSource(_Strict):
    """WebSearch로 실제 확인한 페이지/플랫폼 1곳(질문 탐색 투명성 리포트용)."""

    url: str
    site_name: str = ""
    summary: str = ""


class QuestionChange(_Strict):
    """이번 달 질문 목록에서 무엇을 유지·추가·제거했고 왜 그랬는지."""

    action: Literal["keep", "add", "remove"]
    category: str
    question: str
    reason: str


class ObservedTopic(_Strict):
    """이번 달 웹 트렌드·GPT 후속 질문에서 실제로 관찰된 주제(2개월 연속 판정에 누적)."""

    topic: str
    category: str = ""
    seen_in: list[Literal["web_trend", "suggested_followups"]] = []
    momentum: Literal["surging", "steady", "fading"] = "steady"


class QueryDiscovery(_Strict):
    """QueryDiscoveryAgent 출력: 갱신된 카테고리 + 확인한 출처 + 변경 내역 + 이번 달 관찰 주제."""

    categories: list[ProposedCategory]
    checked_sources: list[CheckedSource] = []
    changes: list[QuestionChange] = []
    observed_topics: list[ObservedTopic] = []


class QuestionPage(_Strict):
    """질문 1개의 담당 페이지. `page` 는 받은 `pages[].file` 중 하나여야 한다(Python 이 검증)."""

    question: str
    page: str
    intent: Literal["most_cited", "most_recommended"] = "most_cited"
    fit: Literal["good", "poor"] = "good"      # poor = 가장 가까운 페이지를 골랐지만 주제가 많이 어긋남
    reason: str = ""
    new_page_suggestion: str = ""              # fit 이 poor 일 때만: 새로 만들면 좋을 페이지(제안일 뿐, 사람이 정한다)


class QuestionPageMap(_Strict):
    """QueryDiscoveryAgent 의 두 번째 호출(질문 → 담당 페이지 짝짓기) 출력."""

    mappings: list[QuestionPage] = []


# 2. PlannerAgent (Step 0 은 agents/planner.py 의 select_target_segment — LLM 없음)
# 원인 유형(`cause_type`)은 Python(Step 0)이 정해 파이프라인 상태에 붙인다 — 플래너 LLM 출력이 아니다.
class PlannerResult(_Strict):
    """플래너 출력(필드 2개): 질문 분석(비교 기준 체크리스트 포함) · 경쟁 대비 격차.

    1) `question_analysis` — 공략 질문의 의도와, 그 질문에 답하는 데 필요한 핵심 요소(비교 기준)를 함께 적는다.
    2) `gaps` — 그 기준으로 경쟁 페이지와 우리 페이지를 비교해 빠졌거나 부족한 것(묻혀 있거나 두루뭉술한 것 포함).

    `cause_type`(geo_index/content_gap)·`goal`·`diagnosis_summary`·`required_evidence` 는 담지 않는다 —
    `cause_type` 은 Python 이 정해 파이프라인 상태에 붙이고(`agents/planner.py`), 수정 파일·방향은 에디터 몫이다.
    """

    question_analysis: str
    gaps: list[str] = Field(default_factory=list)


class Violation(_Strict):
    file: str
    claim: str
    reason: str


class ClaimCheck(_Strict):
    """검수자가 주장 하나를 근거 팩트와 맞대 본 결과(근거 대조표의 한 줄).

    판정을 먼저 내리고 사유를 붙이게 하면 잘 다듬어진 문장이 통과하기 쉽다 — 주장별 대조를 먼저 남기게 하고,
    `conflicting`·`unsupported` 가 하나라도 있으면 Python 이 판정을 `FAIL` 로 고정한다(`agents/verifier.py`).
    """

    file: str = ""
    claim: str
    status: Literal["supported", "conflicting", "unsupported", "not_a_claim"]
    fact_id: str = ""
    note: str = ""


class GateDecision(_Strict):
    decision: Literal["PASS", "FAIL"]
    violations: list[Violation]
    # 주장별 근거 대조표 — 예전 기록·대역 응답 호환을 위해 기본 빈 목록.
    checks: list[ClaimCheck] = Field(default_factory=list)


# 3. EditorAgent
class Patch(_Strict):
    file: str
    diff: str
    cited_fact_ids: list[str]
    rationale: str
    # 이번 패치에 적용한 GEO 기법 ID(`agents/editor_techniques.py`의 후보 중 1~2개). 예전 기록 호환을 위해 기본 빈 목록.
    applied_techniques: list[str] = Field(default_factory=list)


class PatchSet(_Strict):
    patches: list[Patch]


class EditorResult(_Strict):
    """에디터 출력: 수정할 파일 **1개**(`target_file`)와 그 파일의 부분 diff 패치.

    후보(`editable_pages`) 중 어느 파일을 고칠지는 에디터가 정한다 — 플래너는 파일을 고르지 않는다.
    `target_file` 이 후보 밖이면 Python 이 패치에 적힌 파일로 되돌려 검증한다(`agents/editor.py`).
    """

    target_file: str = ""
    patches: list[Patch] = Field(default_factory=list)


# 온보딩 팩트 추출
class ExtractedFact(_Strict):
    type: Literal["hours", "address", "contact", "doctor", "treatment", "product", "other"]
    key: str
    value: str
    source: str
    source_quote: str


class EvidenceItem(_Strict):
    fact_id: str
    type: Literal["treatment", "product", "doctor", "other"]
    key: str
    value: str
    source: str
    source_quote: str
    source_kind: Literal["paper", "medical_news", "official_blog", "official_youtube", "official_threads", "official_instagram"]


class EvidenceSet(_Strict):
    """웹 서처 출력: 추가 검색이 필요했는지(자율 판단) + 그 이유 + 확인된 근거(불필요하면 빈 목록).

    `search_needed` 가 False 면 추가 `WebSearch`/`WebFetch` 를 하지 않았다는 뜻이다 — 이미 받은 검증 팩트·참고
    페이지 본문으로 격차를 메울 수 있다는 판단이므로 검색·토큰을 쓰지 않는다(`evidences` 는 비어 있거나 그 본문에서
    발췌한 것만 담는다).
    """

    search_needed: bool = True
    reason: str = ""
    evidences: list[EvidenceItem] = Field(default_factory=list)


class ExtractedFacts(_Strict):
    facts: list[ExtractedFact]
