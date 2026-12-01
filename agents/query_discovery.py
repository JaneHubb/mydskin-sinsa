from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .base import BaseAgent
from .schemas import QueryDiscovery

KST = timezone(timedelta(hours=9))


class QueryDiscoveryAgent(BaseAgent):
    """도메인 고객 검색 의도 분석가. 웹 검색으로 현 시점 소비자 관심사를 조사해 질문을 설계한다.

    매월 같은 자리(카테고리)에 질문을 쌓아 비교 가능하게 유지하기 위해, 기존 질문 목록·월간 이력·
    GPT 후속 질문 빈도를 함께 받고 바꾼 이유(`changes`)와 확인한 출처(`checked_sources`)를 남긴다.
    """

    name = "query_discovery"
    prompt_file = "query_discovery.md"
    schema = QueryDiscovery
    tools = ["WebSearch"]

    def run(self, brand: str, keyword: str, site_summary: str | None = None, as_of: str | None = None,
            existing: list[dict] | None = None, history: dict | None = None,
            suggested_followups_top: list[dict] | None = None) -> QueryDiscovery:
        # 브랜드명·지역·약력은 넘기지 않는다(질문이 특정 병원에 맞춰지지 않도록). 브랜드는 저장 시에만 붙인다.
        payload = {"keyword": keyword, "site_summary": site_summary,
                   "as_of": as_of or datetime.now(KST).strftime("%Y-%m-%d"),
                   "existing_categories": existing or [],
                   "history": history or {},
                   "suggested_followups_top": suggested_followups_top or []}
        return self._call(payload)
