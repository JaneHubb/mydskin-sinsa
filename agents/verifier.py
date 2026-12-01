"""검수자(Verifier) — 배포 직전 사람 대신 확인하는 Step 4. 원본/diff와 검증 팩트·정책만 대조한다.

플래너가 왜 그 수정을 계획했는지, 에디터가 어떤 근거로 썼는지 알지 못하는 stateless 단발 호출이다.
먼저 파이썬 사전 체크(`prechecks.run_prechecks`)로 보호 파일 침범·금지어·HTML 깨짐·근거 인용을 보고,
하나라도 걸리면 LLM 호출 없이 즉시 `FAIL`. 통과하면 LLM 검수자가 사실 대조·의료광고 규정을 심사한다.
"""
from __future__ import annotations

from .base import BaseAgent
from .prechecks import changed_fragments, norm_path, run_prechecks
from .schemas import GateDecision, PatchSet, Violation


class VerifierAgent(BaseAgent):
    """독립 검수자 — `PASS` 또는 `FAIL` + 위반 목록만 낸다."""

    name = "verifier"
    prompt_file = "verifier.md"
    schema = GateDecision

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
            history=None,  # 에디터 대화와 완전히 분리된 단발 호출
        )
        if d.decision == "FAIL" and not d.violations:
            d = GateDecision(decision="FAIL", violations=[Violation(file="*", claim="", reason="검수자가 사유 없이 반려")])
        if d.violations:
            d = GateDecision(decision="FAIL", violations=d.violations)
        return d, patched
