from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .base import BaseAgent
from .schemas import Patch, PatchSet, Plan, Violation

_KST = timezone(timedelta(hours=9))


class StrategyAgent(BaseAgent):
    """2모드 전략 엔지니어: html(가독성/검색 노출) + content(의료 콘텐츠/공식 채널·논문 보완)."""

    name = "strategy"
    prompt_file = "strategy_html.md"
    schema = PatchSet

    def run(self, plan: Plan, files: dict[str, str], brand_facts: dict, edit_rules: dict,
            violations: list[Violation] | None = None,
            competitor_pages: list[dict] | None = None,
            target: dict | None = None) -> PatchSet:
        """competitor_pages: 이번 주 공략 구간 1등 경쟁 페이지의 구조(소제목·표·FAQ·본문 앞부분).
        target: 이번 주 공략 구간(진단이 고른 이유·목표·`target_question`). 패치가 그 질문에 직접 답하게 한다.

        `competitor_gap_summary` 두 줄이 아니라 실제 구조를 보고, 그 구성(질문형 소제목·표·FAQ)을
        우리 페이지에 맞게 재현·보강하게 한다.
        """
        patches: list[Patch] = []
        for mode, pfile in (("html", "strategy_html.md"), ("content", "strategy_content.md")):
            sub = [t for t in plan.priority_targets if t.strategy_type == mode]
            if not sub:
                continue
            sub_files = {t.file: files.get(t.file, "") for t in sub}
            payload: dict = {
                "plan": {"priority_targets": [t.model_dump() for t in sub]},
                "files": sub_files,
                "brand_facts": brand_facts.get("facts", []),
                "edit_rules": edit_rules,
                "current_kst_time": datetime.now(_KST).strftime("%Y-%m-%d %H:%M KST"),
            }
            if competitor_pages:
                payload["competitor_pages"] = competitor_pages
            if target:  # 이번 주 공략 구간 + target_question — 그 질문에 바로 답하는 구조를 만들게 한다
                payload["target"] = target
            if violations:
                sub_names = set(sub_files)
                sub_v = [v.model_dump() for v in violations if v.file in sub_names or v.file == "*"]
                if sub_v:
                    payload["violations"] = sub_v
            res: PatchSet = self._call(payload, name=f"strategy_{mode}", prompt_file=pfile, schema=PatchSet)
            patches.extend(res.patches)
        return PatchSet(patches=patches)
