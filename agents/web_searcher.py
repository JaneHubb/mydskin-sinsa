"""웹 서처(Web Searcher) — 에디터가 쓸 외부 근거를 모으는 Step 2. `content_gap` 보강이 필요할 때만 도는 외부 근거 수집가.

플래너가 `cause_type == "content_gap"` 으로 진단했을 때만 호출된다(`geo_index` 구조 수정만이면 이 단계는 통째로 건너뛴다).
`WebSearch`로 후보를 찾고 `WebFetch`로 직접 열어 본문을 확인한 근거만 `E001~` 팩트로 돌려준다.
이미 받아 둔 `reference`(논문·의료기사) 페이지가 `reference_page` 로 오면, 그 본문을 직접 근거로 쓰고
같은 내용을 다시 검색하지 않는다(공식 채널·빠진 사실만 `WebSearch`/`WebFetch`).
"""
from __future__ import annotations

from .base import BaseAgent
from .schemas import EvidenceSet, PlannerResult

OFFICIAL_CHANNELS = [
    {"kind": "official_blog", "name": "네이버 블로그", "url": "https://blog.naver.com/mydskin"},
    {"kind": "official_youtube", "name": "YouTube · 리투오빠", "url": "https://www.youtube.com/@Re2OBBA"},
    {"kind": "official_threads", "name": "Threads · 안봉균 원장", "url": "https://www.threads.com/@wilbedoc"},
    {"kind": "official_instagram", "name": "Instagram · 안봉균 원장", "url": "https://www.instagram.com/wilbedoc/"},
]


class WebSearcherAgent(BaseAgent):
    """논문·신뢰 의료기사·원장님 공식 채널 4곳에서 검증된 근거를 수집한다."""

    name = "web_searcher"
    prompt_file = "web_searcher.md"
    schema = EvidenceSet
    # 공식 채널 4곳·논문·인용 페이지를 실제로 열어 확인해야 한다(검색 요약만으로 쓰지 않는다).
    tools = ["WebSearch", "WebFetch"]

    def run(self, diagnosis: PlannerResult, target: dict | None, brand: str,
            cited_pages: list[dict] | None = None, reference_page: dict | None = None) -> list[dict]:
        """`diagnosis`: 플래너의 진단 — `goal`(에디터 목표)과 `required_evidence`(찾아야 할 사실)를 넘긴다.
        파일 선택은 에디터 몫이므로 수정 대상 파일은 넘기지 않는다.
        `reference_page`: Step 0 이 이미 받아 둔 논문·의료기사(`page_kind == "reference"`) 1건.
        있으면 웹 서처는 그 본문에서 바로 `E001~` 근거를 뽑고 중복 `WebSearch` 를 하지 않는다.
        """
        if diagnosis.cause_type != "content_gap":  # 구조·색인 수정만이면 외부 근거가 필요 없다
            return []
        payload: dict = {
            "brand": brand,
            "official_channels": OFFICIAL_CHANNELS,
            "goal": diagnosis.goal,
            "required_evidence": diagnosis.required_evidence,
            "gaps": diagnosis.gaps,
        }
        if target:
            payload["target"] = target
        if cited_pages:
            payload["cited_pages"] = cited_pages
        if reference_page:  # 이미 받은 본문을 그대로 넘긴다 — 출처는 그 URL 하나로 고정된다
            payload["reference_page"] = reference_page
        res: EvidenceSet = self._call(payload)
        out = []
        for idx, ev in enumerate(res.evidences, 1):
            d = ev.model_dump()
            d["fact_id"] = f"E{idx:03d}"
            d["conflict"] = False
            out.append(d)
        return out
