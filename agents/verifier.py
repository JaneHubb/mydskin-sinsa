"""검수자(Verifier) — 배포 직전 사람 대신 확인하는 Step 4. 원본/diff와 검증 팩트·정책만 대조한다.

플래너가 왜 그 수정을 계획했는지, 에디터가 어떤 근거로 썼는지 알지 못하는 stateless 단발 호출이다.
먼저 파이썬 사전 체크(`prechecks.run_prechecks`)로 보호 파일 침범·금지어·HTML 깨짐·근거 인용을 보고,
하나라도 걸리면 LLM 호출 없이 즉시 `FAIL`. 통과하면 LLM 검수자가 사실 대조·의료광고 규정을 심사한다.

LLM 검수자는 판정 전에 주장별 근거 대조표(`checks`)를 먼저 남기고, `enforce_gate` 가 그 대조표로 판정을 고정한다
(대조표에 `conflicting`·`unsupported` 가 있으면 LLM 이 `PASS` 라고 써도 `FAIL`). 반려 이력은 이 단계에 넘어오지 않는다.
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
               edit_rules: dict, strict_omission_check: bool = False,
               design_kit: dict | None = None) -> tuple[GateDecision, dict[str, str]]:
        """원본 vs diff + brand_facts만 대조. 반환: (판정, 패치 적용 후 파일 내용)."""
        violations, patched = run_prechecks(originals, patches.patches, brand_facts, site_profile, edit_rules,
                                            strict_omission_check, design_kit)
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
        return enforce_gate(d), patched


# 근거 대조표에서 이 상태가 하나라도 나오면 LLM 판정과 무관하게 반려한다.
FAILING_STATUSES = {"conflicting": "팩트와 값이 다르거나 팩트보다 강한 표현", "unsupported": "직접 뒷받침하는 팩트 없음"}


def enforce_gate(d: GateDecision) -> GateDecision:
    """LLM 판정을 근거 대조표(`checks`)와 맞춰 고정한다 — 대조표와 판정이 따로 놀지 않게 하는 결정적 규칙.

    1. `checks` 에 `conflicting`·`unsupported` 가 있는데 그 주장이 `violations` 에 없으면 위반으로 올린다.
    2. 위반이 하나라도 있으면 판정은 `FAIL`(LLM 이 `PASS` 라고 써도).
    3. `FAIL` 인데 사유가 비면 사유 없는 반려로 기록한다.
    """
    violations = list(d.violations)
    listed = {v.claim.strip() for v in violations}
    for c in d.checks:
        if c.status in FAILING_STATUSES and c.claim.strip() not in listed:
            why = c.note.strip() or FAILING_STATUSES[c.status]
            fact = f" (대조 팩트 {c.fact_id})" if c.fact_id else ""
            violations.append(Violation(file=c.file or "*", claim=c.claim, reason=f"{why}{fact}"))
            listed.add(c.claim.strip())
    if d.decision == "FAIL" and not violations:
        violations = [Violation(file="*", claim="", reason="검수자가 사유 없이 반려")]
    return GateDecision(decision="FAIL" if violations else "PASS", violations=violations, checks=d.checks)
