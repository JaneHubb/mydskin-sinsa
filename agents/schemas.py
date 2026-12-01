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


# 2. PlannerAgent (Step 0 은 agents/planner.py 의 select_target_segment — LLM 없음)
# 원인 유형(`cause_type`)은 Python(Step 0)이 정하고, 플래너는 순수 진단만 한다 — 파일 선택은 에디터(Step 3) 몫이다.
class PlannerResult(_Strict):
    """플래너 출력(순수 진단): 왜 지는지 · 무엇이 없는지 · 에디터에게 줄 1문장 목표.

    `cause_type` 은 Python 이 정한 값을 그대로 되돌려 받는다(`geo_index` = 구조·색인 문제,
    `content_gap` = 추천·의료 답변 근거 내용 부족). 수정 파일·편집 방식은 담지 않는다.
    """

    cause_type: Literal["geo_index", "content_gap"]
    diagnosis_summary: str
    gaps: list[str] = Field(default_factory=list)
    required_evidence: list[str] = Field(default_factory=list)
    goal: str = ""


class Violation(_Strict):
    file: str
    claim: str
    reason: str


class GateDecision(_Strict):
    decision: Literal["PASS", "FAIL"]
    violations: list[Violation]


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
    evidences: list[EvidenceItem]


class ExtractedFacts(_Strict):
    facts: list[ExtractedFact]
