from __future__ import annotations

from .base import BaseAgent
from .schemas import EvidenceSet, Plan, Weakness

OFFICIAL_CHANNELS = [
    {"kind": "official_blog", "name": "네이버 블로그", "url": "https://blog.naver.com/mydskin"},
    {"kind": "official_youtube", "name": "YouTube · 리투오빠", "url": "https://www.youtube.com/@Re2OBBA"},
    {"kind": "official_threads", "name": "Threads · 안봉균 원장", "url": "https://www.threads.com/@wilbedoc"},
    {"kind": "official_instagram", "name": "Instagram · 안봉균 원장", "url": "https://www.instagram.com/wilbedoc/"},
]


class EvidenceResearchAgent(BaseAgent):
    """논문·신뢰 의료기사·원장님 공식 채널 4곳에서 검증된 근거를 수집."""

    name = "evidence_research"
    prompt_file = "evidence_research.md"
    schema = EvidenceSet
    # 공식 채널 4곳·논문·cited_pages 를 실제로 열어 확인해야 한다(검색 요약만으로 쓰지 않는다).
    tools = ["WebSearch", "WebFetch"]

    def run(
        self,
        plan: Plan,
        weaknesses: list[Weakness],
        brand: str,
        cited_pages: list[dict] | None = None,
    ) -> list[dict]:
        content_targets = [t.model_dump() for t in plan.priority_targets if t.strategy_type == "content"]
        if not content_targets:
            return []
        payload: dict = {
            "brand": brand,
            "official_channels": OFFICIAL_CHANNELS,
            "priority_targets": content_targets,
            "weaknesses": [w.model_dump() for w in weaknesses],
        }
        if cited_pages:
            payload["cited_pages"] = cited_pages
        res: EvidenceSet = self._call(payload)
        out = []
        for idx, ev in enumerate(res.evidences, 1):
            d = ev.model_dump()
            d["fact_id"] = f"E{idx:03d}"
            d["conflict"] = False
            out.append(d)
        return out
