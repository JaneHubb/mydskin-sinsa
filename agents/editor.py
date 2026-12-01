"""에디터(Editor) — 검수(Verifier)에 넘길 부분 diff 패치를 만드는 Step 3. 플래너가 정한 수정 목표 1개를,
이번 주 공략 카테고리(질문)의 1등 경쟁 페이지 구조를 참고해 실제 파일 수정으로 옮긴다.

담당(`strategy_type`)에 따라 프롬프트가 나뉜다.
- `html`: 구조·태그 보강(`editor_html.md`) — 가독성·검색 노출
- `content`: 의료 정보·소식 보강(`editor_content.md`) — 웹 서처가 모은 근거로 내용 보강

논문 기반 GEO 기법은 Python(`agents/editor_techniques.py`)이 먼저 좁힌다 — `strategy_type`·질문 유형(`target.intent`)·
지난 사이클 효과(`Globe` 식 쿨다운)로 후보 최대 3개를 넘기고, 에디터는 그중 1~2개만 골라 적용한다
(`Patch.applied_techniques`). 효과 없던 기법은 다음 주 후보에서 자동으로 빠진다.

두 경우 모두 전체 재작성 없이 변경 비율 30% 미만의 부분 패치만 낸다. 검수(Verifier) 반려 사유(`violations`)를
받으면 지적된 문제를 모두 고친 패치로 다시 낸다.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .base import BaseAgent
from .schemas import Patch, PatchSet, Plan, Violation
from .editor_techniques import select_candidate_techniques

_KST = timezone(timedelta(hours=9))

MODES = (("html", "editor_html", "editor_html.md"), ("content", "editor_content", "editor_content.md"))


class EditorAgent(BaseAgent):
    """2모드 에디터: html(가독성·검색 노출) + content(의료 콘텐츠·공식 채널 근거 보완)."""

    name = "editor"
    prompt_file = "editor_html.md"
    schema = PatchSet

    def run(self, plan: Plan, files: dict[str, str], brand_facts: dict, edit_rules: dict,
            violations: list[Violation] | None = None, competitor_page: dict | None = None,
            target: dict | None = None, previous_cycle: dict | None = None) -> PatchSet:
        """competitor_page: 이번 주 공략 카테고리 1등 경쟁 페이지 1건(URL·제목·구조·본문).
        target: 이번 주 공략 카테고리(선정 이유·목표·`target_question`). 패치가 그 질문에 직접 답하게 한다.
        previous_cycle: 직전 배포 사이클의 효과(`effect`·`applied_techniques`) — 효과 없던 기법을 후보에서 뺀다.
        """
        patches: list[Patch] = []
        intent = (target or {}).get("intent")
        for mode, name, prompt in MODES:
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
            candidates = select_candidate_techniques(mode, intent, previous_cycle)
            if candidates:  # Python 사전 필터링 결과 — 에디터는 이 목록 안에서만 고른다
                payload["candidate_techniques"] = candidates
            if competitor_page:
                payload["competitor_page"] = competitor_page
            if target:  # 이번 주 공략 카테고리 + target_question — 그 질문에 바로 답하는 구조를 만들게 한다
                payload["target"] = target
            if violations:
                sub_names = set(sub_files)
                sub_v = [v.model_dump() for v in violations if v.file in sub_names or v.file == "*"]
                if sub_v:
                    payload["violations"] = sub_v
            res: PatchSet = self._call(payload, name=name, prompt_file=prompt, schema=PatchSet)
            patches.extend(res.patches)
        return PatchSet(patches=patches)
