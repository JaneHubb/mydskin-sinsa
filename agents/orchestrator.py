from __future__ import annotations

from .base import BaseAgent
from .prechecks import changed_fragments, is_editable, is_protected, norm_path, run_prechecks
from .schemas import Diagnosis, GateDecision, PatchSet, Plan, PriorityTarget, Violation


class OrchestratorAgent(BaseAgent):
    """2모드: plan()=실무 총괄 PM, review()=의료광고·팩트체크 감사관(독립 stateless)."""

    name = "orchestrator_planning"

    def __init__(self, llm):
        super().__init__(llm)
        self.planning_history: list[dict] = []  # 플래닝 모드 전용. review()는 절대 참조하지 않는다.

    # ----- 플래닝 모드 -----
    def plan(self, diagnosis: Diagnosis, site_profile: dict, brand_facts: dict,
             audit_findings: list[dict] | None = None, target: dict | None = None,
             competitor_pages: list[dict] | None = None, previous_cycle: dict | None = None) -> Plan:
        """target: 진단이 고른 이번 주 공략 구간 1개. competitor_pages: 그 구간 1등 경쟁 페이지 구조(축약).
        previous_cycle: 직전 배포 사이클의 전/후 효과(닫힌 피드백)."""
        facts = brand_facts.get("facts", [])
        payload: dict = {
            "weaknesses": diagnosis.model_dump()["weaknesses"],
            "editable_pages": site_profile.get("editable_pages", []) + site_profile.get("doc_files", []),
            "brand_facts": facts,
            "audit_findings": audit_findings or [],
        }
        if target:
            payload["target"] = target
        if competitor_pages:
            payload["competitor_pages"] = competitor_pages
        if previous_cycle:
            payload["previous_cycle"] = previous_cycle
        plan: Plan = self._call(payload, name="orchestrator_planning", prompt_file="orchestrator_planning.md",
                                schema=Plan, history=self.planning_history)
        usable = {f["fact_id"] for f in facts if not f.get("conflict")}
        targets = []
        for t in plan.priority_targets:  # 범위 밖 파일·미검증 팩트는 코드로 제거
            f = norm_path(t.file)
            if is_editable(f, site_profile) and not is_protected(f, site_profile):
                targets.append(PriorityTarget(
                    file=f, goal=t.goal,
                    allowed_fact_ids=[i for i in t.allowed_fact_ids if i in usable],
                    strategy_type=t.strategy_type,
                ))
        return Plan(priority_targets=targets)

    # ----- 검수/게이트키퍼 모드 -----
    def review(self, originals: dict[str, str], patches: PatchSet, brand_facts: dict, site_profile: dict,
               edit_rules: dict, strict_omission_check: bool = False) -> tuple[GateDecision, dict[str, str]]:
        """원본 vs diff + brand_facts만 대조. 반환: (판정, 패치 적용 후 파일 내용)."""
        violations, patched = run_prechecks(originals, patches.patches, brand_facts, site_profile, edit_rules,
                                            strict_omission_check)
        if violations:  # 사전 체크 실패 시 LLM 호출 없이 즉시 반려
            return GateDecision(decision="FAIL", violations=violations), patched
        changes, cited = [], {}
        for p in patches.patches:
            cited.setdefault(norm_path(p.file), []).extend(p.cited_fact_ids)
        for f, ids in cited.items():
            changes.append({
                "file": f, "original": originals.get(f, ""),
                "diff": "\n".join(p.diff for p in patches.patches if norm_path(p.file) == f),
                "changed_fragments": changed_fragments(originals.get(f, ""), patched[f]),
                "cited_fact_ids": sorted(set(ids)),
            })
        d: GateDecision = self._call(
            {
                "strict_omission_check": strict_omission_check,
                "brand_facts": brand_facts.get("facts", []),
                "site_policies": edit_rules.get("site_policies", []),
                "changes": changes,
            },
            name="orchestrator_gatekeeper", prompt_file="orchestrator_gatekeeper.md", schema=GateDecision,
            history=None,  # 플래닝 히스토리와 완전히 분리된 단발 호출
        )
        if d.decision == "FAIL" and not d.violations:
            d = GateDecision(decision="FAIL", violations=[Violation(file="*", claim="", reason="감사관이 사유 없이 반려")])
        if d.violations:
            d = GateDecision(decision="FAIL", violations=d.violations)
        return d, patched
