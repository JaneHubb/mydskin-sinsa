from __future__ import annotations

from .base import BaseAgent
from .schemas import PatchSet, Plan, Violation


class StrategyAgent(BaseAgent):
    """보수적 GEO/HTML 최적화 엔지니어: 최소 부분 diff 패치만 생성."""

    name = "strategy"
    prompt_file = "strategy.md"
    schema = PatchSet

    def run(self, plan: Plan, files: dict[str, str], brand_facts: dict, edit_rules: dict,
            violations: list[Violation] | None = None) -> PatchSet:
        payload = {
            "plan": plan.model_dump(),
            "files": files,
            "brand_facts": brand_facts.get("facts", []),
            "edit_rules": edit_rules,
        }
        if violations:
            payload["violations"] = [v.model_dump() for v in violations]
        return self._call(payload)
