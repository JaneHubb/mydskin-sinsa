from __future__ import annotations

from .base import BaseAgent
from .schemas import Diagnosis


class DiagnosisAgent(BaseAgent):
    """냉정한 GEO·콘텐츠 비교 분석가."""

    name = "diagnosis"
    prompt_file = "diagnosis.md"
    schema = Diagnosis

    def run(self, summary: list[dict], competitor_patterns: list[dict]) -> Diagnosis:
        d: Diagnosis = self._call({"summary": summary, "competitor_patterns": competitor_patterns})
        # 수치는 LLM 출력이 아니라 수집 데이터로 덮어쓴다(환각 방지). 표본 없는 구간은 버린다.
        truth = {(s["keyword"], s["category"]): s for s in summary}
        kept = []
        for w in d.weaknesses:
            s = truth.get((w.keyword, w.category))
            if s:
                kept.append(w.model_copy(update={k: float(s[k]) for k in ("citation_rate", "recommendation_rate", "mention_rate")}))
        return Diagnosis(weaknesses=kept)
