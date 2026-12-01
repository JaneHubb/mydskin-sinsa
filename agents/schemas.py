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
class PriorityTarget(_Strict):
    file: str
    goal: str
    allowed_fact_ids: list[str]
    strategy_type: Literal["html", "content"] = "html"


class Plan(_Strict):
    priority_targets: list[PriorityTarget]


class PlannerDiagnosis(_Strict):
    """플래너의 원인 진단: 인용·추천이 안 되는 이유를 한 갈래로 정한다."""

    cause_type: Literal["geo_index", "content_gap"]
    diagnosis_summary: str


class PlannerResult(_Strict):
    """플래너 출력: 원인 진단 + 이번 주 수정 목표(파일 1개)."""

    diagnosis: PlannerDiagnosis
    plan: Plan

    @field_validator("plan")
    @classmethod
    def _single_file(cls, v: Plan) -> Plan:
        return Plan(priority_targets=v.priority_targets[:1])  # 한 주에 파일 1개 원칙


class Violation(_Strict):
    file: str
    claim: str
    reason: str


class GateDecision(_Strict):
    decision: Literal["PASS", "FAIL"]
    violations: list[Violation]


# 4. EditorAgent
class Patch(_Strict):
    file: str
    diff: str
    cited_fact_ids: list[str]
    rationale: str
    # 이번 패치에 적용한 GEO 기법 ID(`agents/editor_techniques.py`의 후보 중 1~2개). 예전 기록 호환을 위해 기본 빈 목록.
    applied_techniques: list[str] = Field(default_factory=list)


class PatchSet(_Strict):
    patches: list[Patch]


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
