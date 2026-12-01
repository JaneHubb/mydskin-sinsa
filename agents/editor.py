"""에디터(Editor) — 검수(Verifier)에 넘길 부분 diff 패치를 만드는 Step 3.

플래너는 질문 분석·격차(`question_analysis`·`gaps`)만 내고, **어느 파일 하나를 어떻게 고칠지는 이 단계가 정한다**: 후보 파일
(`editable_pages`, 전문은 `files`, 구조는 `own_pages`) 중 격차를 가장 잘 메우는 **1개**를 골라 `target_file` 로
밝히고, 그 파일의 부분 diff 패치를 낸다(한 주에 파일 1개 원칙).

원인 유형(`cause_type`)이 프롬프트를 가른다 — 플래너 LLM 출력이 아니라 Python 이 정해 넘긴 값이다.
- `geo_index`: 구조·태그 보강(`editor_html.md`) — 가독성·검색 노출
- `content_gap`: 의료 정보·소식 보강(`editor_content.md`) — 웹 서처가 모은 근거로 내용 보강

논문 기반 GEO 기법은 Python(`agents/editor_techniques.py`)이 먼저 좁힌다 — `cause_type`·질문 유형(`target.intent`)·
지난 사이클 효과(`Globe` 식 쿨다운)로 후보 최대 3개를 넘기고, 에디터는 그중 1~2개만 골라 적용한다
(`Patch.applied_techniques`). 효과 없던 기법은 다음 주 후보에서 자동으로 빠진다.

두 경우 모두 전체 재작성 없이 변경 비율 30% 미만의 부분 패치만 낸다. 검수(Verifier) 반려 사유(`violations`)를
받으면 지적된 문제를 모두 고친 패치로 다시 낸다.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .base import BaseAgent
from .design_kit import editor_kit
from .editor_techniques import select_candidate_techniques
from .prechecks import norm_path
from .schemas import EditorResult, Patch, PlannerResult, Violation

_KST = timezone(timedelta(hours=9))

# 원인 유형 → (LLM 호출 이름, 프롬프트 파일)
MODES = {"geo_index": ("editor_html", "editor_html.md"), "content_gap": ("editor_content", "editor_content.md")}


def pick_target_file(res: EditorResult, editable_pages: list[str], multi_file: bool = False) -> EditorResult:
    """에디터가 고른 `target_file` 을 후보(`editable_pages`)로 검증해 파일 1개만 남긴다.

    - 고른 파일이 후보 밖이거나 비었으면 패치에 적힌 파일 중 후보에 있는 것으로 되돌린다(안전한 대체).
    - 그래도 후보 안에 파일이 없으면 `target_file` 을 비우고 패치도 비운다 — 파이프라인이 `no_plan` 으로 끝낸다.
    """
    allowed = [norm_path(f) for f in editable_pages]
    patches: list[Patch] = list(res.patches or [])
    chosen = norm_path(res.target_file) if res.target_file else ""
    if chosen not in allowed:
        chosen = next((norm_path(p.file) for p in patches if norm_path(p.file) in allowed), "")
    if multi_file:  # 사이트 전체 검토(메인·llms.txt·sitemap.xml): 받은 파일마다 패치 1개씩 허용
        kept, seen = [], set()
        for p in patches:
            f = norm_path(p.file)
            if f in allowed and f not in seen:
                seen.add(f)
                kept.append(p)
        return EditorResult(target_file=chosen if kept else "", patches=kept)
    kept = [p for p in patches if chosen and norm_path(p.file) == chosen][:1]  # 파일 1개 원칙
    return EditorResult(target_file=chosen, patches=kept)


class EditorAgent(BaseAgent):
    """진단을 받아 수정할 파일 1개를 고르고 부분 diff 패치를 만드는 에디터."""

    name = "editor"
    prompt_file = "editor_html.md"
    schema = EditorResult

    def run(self, *, diagnosis: PlannerResult, cause_type: str, editable_pages: list[str], files: dict[str, str],
            brand_facts: dict, edit_rules: dict, own_pages: list[dict] | None = None,
            violations: list[Violation] | None = None, competitor_page: dict | None = None,
            target: dict | None = None, previous_cycle: dict | None = None,
            revision_history: list[dict] | None = None, design_kit: dict | None = None,
            multi_file: bool = False) -> EditorResult:
        """`diagnosis`: 플래너의 2필드(`question_analysis`·`gaps`) — 무엇이 부족한지가 패치 방향이다.
        `cause_type`: Python 이 정한 원인 유형(`geo_index`/`content_gap`) — 프롬프트와 GEO 기법 후보를 가른다.
        `editable_pages`·`files`·`own_pages`: 고를 수 있는 후보 파일과 그 현재 내용·구조(에디터가 1개를 고른다).
        `target`: 공략 카테고리·질문(선정 이유·`target_question`). 패치가 그 질문에 직접 답하게 한다.
        `previous_cycle`: 직전 배포 사이클의 효과(`effect`·`applied_techniques`) — 효과 없던 기법을 후보에서 뺀다.
        `violations`: 직전 시도의 위반 목록. `revision_history`: 이번 사이클에서 반려된 시도 전부(시도별 패치·위반, 누적).
        """
        name, prompt = MODES[cause_type]
        allowed = [norm_path(f) for f in editable_pages]
        payload: dict = {
            "diagnosis": {"cause_type": cause_type, **diagnosis.model_dump()},
            "target": target or {},
            "editable_pages": allowed,
            "files": {f: files.get(f, "") for f in allowed if f in files},
            "own_pages": own_pages or [],
            "brand_facts": brand_facts.get("facts", []),
            "edit_rules": edit_rules,
            "current_kst_time": datetime.now(_KST).strftime("%Y-%m-%d %H:%M KST"),
        }
        candidates = select_candidate_techniques(cause_type, (target or {}).get("intent"), previous_cycle)
        if candidates:  # Python 사전 필터링 결과 — 에디터는 이 목록 안에서만 고른다
            payload["candidate_techniques"] = candidates
        if design_kit is not None:  # 이 사이트에서 쓸 수 있는 클래스·스타일 있는 태그·보통 문단 길이
            payload["design_kit"] = editor_kit(design_kit)
        if competitor_page:
            payload["competitor_page"] = competitor_page
        if violations:
            payload["violations"] = [v.model_dump() for v in violations]
        if revision_history:  # 이번 사이클에서 반려된 시도 전부(누적) — 앞 시도의 지적을 되풀이하지 않게 한다
            payload["revision_history"] = revision_history
        res: EditorResult = self._call(payload, name=name, prompt_file=prompt, schema=EditorResult)
        return pick_target_file(res, allowed, multi_file)
