"""웹 서처(Web Searcher) — 에디터가 쓸 외부 근거를 모으는 Step 2. 새 사실이 필요할 때만 도는 외부 근거 수집가.

파이프라인은 플래너 격차에 **새 사실이 있어야 메워지는 줄**(`팩트 없음`)이 있을 때만 이 단계를 부른다(`needed=True`) —
원인 유형(`geo_index`/`content_gap`)과는 무관하다. 격차에 유형 표시가 없는 예전 형식이면 `content_gap` 일 때만 돈다.
넘겨받은 것은 플래너의 2필드(`question_analysis`·`gaps`)·검증 팩트(`brand_facts`)·이미 받아 둔 참고 페이지
(`competitor_page`, `reference` 논문·기사 본문)다. **추가 웹 검색이 필요한지는 이 단계가 스스로 판단한다** —
가진 팩트·본문으로 `gaps`를 메울 수 있으면 `WebSearch` 없이 `evidences: []`(또는 본문 발췌)를 돌려주고,
부족한 항목이 남을 때만 `WebSearch`로 찾고 `WebFetch`로 직접 열어 확인한 근거만 `E001~` 팩트로 돌려준다.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .base import BaseAgent
from .schemas import EvidenceSet, PlannerResult

OFFICIAL_CHANNELS = [
    {"kind": "official_blog", "name": "네이버 블로그", "url": "https://blog.naver.com/mydskin"},
    {"kind": "official_youtube", "name": "YouTube · 리투오빠", "url": "https://www.youtube.com/@Re2OBBA"},
    {"kind": "official_threads", "name": "Threads · 안봉균 원장", "url": "https://www.threads.com/@wilbedoc"},
    {"kind": "official_instagram", "name": "Instagram · 안봉균 원장", "url": "https://www.instagram.com/wilbedoc/"},
]


@dataclass
class WebSearchOutcome:
    """웹 서처 결과: **스스로 판단한** 검색 필요 여부(`search_needed`)·이유(`reason`) + 확인된 근거(`E001~`).

    `search_needed == False` 면 추가 `WebSearch`/`WebFetch` 를 하지 않았다는 뜻이다 — 이미 가진 팩트·참고 페이지
    본문으로 충분하다고 판단했다는 것이고, 그 본문에서 발췌한 근거가 있으면 `evidences` 에 들어온다.
    """

    search_needed: bool = False
    reason: str = ""
    evidences: list[dict] = field(default_factory=list)


class WebSearcherAgent(BaseAgent):
    """`gaps`·`brand_facts`·참고 페이지 본문을 보고 검색이 필요한지 스스로 정하고, 확인된 근거만 수집한다."""

    name = "web_searcher"
    prompt_file = "web_searcher.md"
    schema = EvidenceSet
    # 근거를 실제로 열어 확인해야 한다(검색 요약만으로 쓰지 않는다) — 검색이 필요하다고 판단했을 때만 쓴다.
    tools = ["WebSearch", "WebFetch"]

    def run(self, analysis: PlannerResult, *, cause_type: str, target: dict | None, brand: str,
            needed: bool | None = None,
            brand_facts: dict | None = None, cited_pages: list[dict] | None = None,
            competitor_page: dict | None = None) -> WebSearchOutcome:
        """`analysis`: 플래너의 2필드(`question_analysis`·`gaps`) — 파일이 아니라 '무엇이 부족한가'를 넘긴다.
        `cause_type`: Python 이 정한 원인 유형.
        `needed`: 이 단계를 돌릴지 — 파이프라인이 '새 사실이 필요한 격차(`팩트 없음`)가 있는가'로 정해 넘긴다.
        True 면 원인 유형과 무관하게 돌고, False 면 건너뛴다. None(직접 호출) 이면 예전 기준대로 `content_gap` 일 때만 돈다.
        `brand_facts`: 이미 검증된 팩트(`F...`) — 여기 있는 사실은 다시 검색하지 않는다.
        `competitor_page`: Step 0 이 이미 받아 둔 논문·의료기사(`page_kind == "reference"`) 페이지 1건 —
        본문(`text`)이 있으면 그 안에서 바로 근거를 발췌하고 같은 내용을 다시 검색하지 않는다.
        `cited_pages`: AI 답변에 이미 인용된 페이지(있으면 그 URL을 열어 문장을 확인한다).
        """
        if needed is False:
            return WebSearchOutcome(search_needed=False, reason="새 사실이 필요한 격차가 없어 외부 근거가 필요 없음")
        if needed is None and cause_type != "content_gap":  # 구조·색인 수정만이면 외부 근거가 필요 없다
            return WebSearchOutcome(search_needed=False, reason="geo_index(구조·색인) 수정만이라 외부 근거가 필요 없음")
        payload: dict = {
            "brand": brand,
            "cause_type": cause_type,
            "question_analysis": analysis.question_analysis,
            "gaps": list(analysis.gaps),
            "brand_facts": list((brand_facts or {}).get("facts", [])),
            "official_channels": OFFICIAL_CHANNELS,
        }
        if target:
            payload["target"] = target
        if cited_pages:
            payload["cited_pages"] = cited_pages
        if competitor_page:  # 이미 받은 본문을 그대로 넘긴다 — 출처는 그 URL 하나로 고정된다
            payload["competitor_page"] = competitor_page
        res: EvidenceSet = self._call(payload)
        out = []
        for idx, ev in enumerate(res.evidences, 1):
            d = ev.model_dump()
            d["fact_id"] = f"E{idx:03d}"
            d["conflict"] = False
            out.append(d)
        return WebSearchOutcome(search_needed=bool(res.search_needed), reason=str(res.reason or "").strip(),
                                evidences=out)
