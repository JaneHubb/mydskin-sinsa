from __future__ import annotations

from .base import BaseAgent
from .schemas import QuerySet


class QueryDiscoveryAgent(BaseAgent):
    """도메인 고객 검색 의도 분석가."""

    name = "query_discovery"
    prompt_file = "query_discovery.md"
    schema = QuerySet

    def run(self, brand: str, keyword: str, site_summary: str | None = None) -> QuerySet:
        qs: QuerySet = self._call({"brand": brand, "keyword": keyword, "site_summary": site_summary})
        return qs.model_copy(update={"brand": brand, "keyword": keyword})
