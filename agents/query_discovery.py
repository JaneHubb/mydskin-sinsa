from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .base import BaseAgent
from .schemas import QuerySet

KST = timezone(timedelta(hours=9))


class QueryDiscoveryAgent(BaseAgent):
    """도메인 고객 검색 의도 분석가. 웹 검색으로 현 시점 소비자 관심사를 조사해 질문을 설계한다."""

    name = "query_discovery"
    prompt_file = "query_discovery.md"
    schema = QuerySet
    tools = ["WebSearch"]

    def run(self, brand: str, keyword: str, site_summary: str | None = None, as_of: str | None = None) -> QuerySet:
        # 브랜드명·지역·약력은 넘기지 않는다(질문이 특정 병원에 맞춰지지 않도록). 브랜드는 저장 시에만 붙인다.
        payload = {"keyword": keyword, "site_summary": site_summary,
                   "as_of": as_of or datetime.now(KST).strftime("%Y-%m-%d")}
        qs: QuerySet = self._call(payload)
        return qs.model_copy(update={"brand": brand, "keyword": keyword})
