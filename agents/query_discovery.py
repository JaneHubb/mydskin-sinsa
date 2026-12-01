from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .base import BaseAgent
from .schemas import QueryDiscovery

KST = timezone(timedelta(hours=9))


class QueryDiscoveryAgent(BaseAgent):
    """도메인 고객 검색 의도 분석가. 웹 검색으로 현 시점 소비자 관심사를 조사해 질문을 설계한다.

    **최초 목록 생성(existing 없음)과 월간 갱신(existing 있음)을 같은 프롬프트·같은 규칙으로 처리한다.**
    질문은 교과서형 정의가 아니라 환자가 병원을 고르는 판단에 쓰는 형태(시술 선택 기준·통증·다운타임
    관리·정품·용량 확인·상담 절차·비용 산정 구조)로 설계하고, 후속 질문은 그 주제를 "병원에서 어떻게
    확인하고 고를지"로 잇는다(`prompts/query_discovery.md`의 카테고리별 설계 방향).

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
