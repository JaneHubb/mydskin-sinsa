"""에이전트 간 통신 스키마(고정). 모든 에이전트 출력은 여기 모델로 검증된다."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, field_validator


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


# 2. DiagnosisAgent
class Weakness(_Strict):
    keyword: str
    category: str
    citation_rate: float
    recommendation_rate: float
    mention_rate: float
    cause_type: Literal["geo_index", "content_gap"]
    competitor_gap_summary: str


class Diagnosis(_Strict):
    weaknesses: list[Weakness]


# 3. OrchestratorAgent
class PriorityTarget(_Strict):
    file: str
    goal: str
    allowed_fact_ids: list[str]
    strategy_type: Literal["html", "content"] = "html"


class Plan(_Strict):
    priority_targets: list[PriorityTarget]


class Violation(_Strict):
    file: str
    claim: str
    reason: str


class GateDecision(_Strict):
    decision: Literal["PASS", "FAIL"]
    violations: list[Violation]


# 4. StrategyAgent
class Patch(_Strict):
    file: str
    diff: str
    cited_fact_ids: list[str]
    rationale: str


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
