"""주간 개선 사이클 — 4단계 선형 구조: Planner → [Web Searcher] → Editor → Verifier → 배포.

Step 0(Python) `select_target_segment` 가 성적표에서 이번 주 공략 카테고리·질문 1개를 고르고 원인 유형(`cause_type`)의
잠정값을 정하며(최종값은 플래너 격차의 유형 분포로 다시 정한다 — `planner.resolve_cause_type`), 그 **공략 질문에서 1등인 경쟁 페이지** 1건만 읽는다(질문에 쌓인 페이지가 없을 때만 카테고리 1등으로 대체,
`page_kind`로 clinic/reference 구분) → Step 1 `Planner`(**질문 분석 + 격차** — 파일을 고르지 않는다) → Step 2 `Web Searcher`
(새 사실이 필요한 격차(`팩트 없음`)가 있을 때만 — 가진 팩트·참고 페이지 본문으로 충분한지 **스스로 판단**해 필요할 때만 검색) → Step 3 `Editor`(후보 파일 중
**수정할 1개를 고르고** 부분 diff 패치) → Step 4 `Verifier`(독립 검수, 최대 2회 반려 루프) → Step 5 Python `Publisher`.

반려 루프의 정보 흐름은 한 방향으로만 쌓인다: 반려된 시도(패치 + 위반)는 `revision_history` 로 **누적**되어 다음 시도의
에디터에게 전부 넘어가고, 검수자(Verifier)에게는 어떤 시도에서도 넘어가지 않는다 — 검수자는 매번 원본·새 패치·팩트·정책만
받는 stateless 단발 호출이다. 공략 질문은 첫 질문 + 후속 질문 **묶음**(`target.followups`)으로 다룬다.

에디터에게 줄 GEO 기법 후보는 Python(`agents/editor_techniques.py`, AgentGEO·AutoGEO·Globe)이 원인 유형·질문 유형·
지난 사이클 효과로 최대 3개까지 미리 걸러 넘기고, 에디터가 고른 기법 ID(`applied_techniques`)를 기록·보고서·다음 주
쿨다운에 쓴다.

외부 의존은 모두 주입식(repo.read, publisher.publish, summary_provider)이라 논문 실험에서
run_revision_loop()만 따로 떼어 쓸 수 있다.
"""
from __future__ import annotations

import json
import re
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from .planner_analysis import (category_page, category_targets, fetch_competitor_pages, own_page_structures,
                               page_usable, rank_editable_pages, reference_page_for_searcher)
from .question_pages import (SITE_LEVEL_FILES, all_questions, ensure_question_pages, lookup, site_inventory,
                             site_scope)
from .design_kit import build_design_kit, kit_problem
from .editor import EditorAgent
from .llm import models_used
from .planner import (FLIP_STREAK, PlannerAgent, gap_tag_counts, gaps_needing_facts, planner_state, planner_target,
                      resolve_cause_type, select_target_segment)
from .prechecks import editable_files, norm_path
from .query_discovery import QueryDiscoveryAgent
from .query_tracking import (HISTORY_FILE, history_payload, load_history, month_str, reconcile, render_report,
                             save_history, update_history)
from .schemas import Category, GateDecision, PatchSet, PlannerResult, Query, QuerySet, Violation
from .editor_techniques import technique_cooldowns, technique_label
from .verifier import VerifierAgent
from .web_searcher import WebSearchOutcome, WebSearcherAgent

KST = timezone(timedelta(hours=9))


@dataclass
class RevisionResult:
    decision: str
    rejections: int
    patches: PatchSet | None
    patched_files: dict[str, str]
    attempts: list[dict] = field(default_factory=list)  # 실험 로그용 전체 트레이스
    target_file: str = ""  # 에디터가 고른 수정 파일(검수 통과 전에도 무엇을 고르려 했는지 남긴다)


def _scope_violations(patches: PatchSet, editable_pages: list[str]) -> list[Violation]:
    """에디터 패치가 수정 가능한 후보 파일 안에 있는지만 본다(팩트·금지어는 `prechecks`가 본다)."""
    allowed = {norm_path(f) for f in editable_pages}
    out = []
    for p in patches.patches:
        f = norm_path(p.file)
        if f not in allowed:
            out.append(Violation(file=p.file, claim=p.file, reason="수정 가능한 파일 목록(editable_pages)에 없는 파일"))
    if not patches.patches:
        out.append(Violation(file="*", claim="", reason="패치가 비어 있음(수정할 파일을 고르지 못함)"))
    return out


def run_revision_loop(*, diagnosis: PlannerResult, cause_type: str, files: dict[str, str], brand_facts: dict,
                      edit_rules: dict, site_profile: dict, editor: EditorAgent, verifier: VerifierAgent,
                      max_rejections: int = 2, strict_omission_check: bool = False,
                      competitor_page: dict | None = None, target: dict | None = None,
                      previous_cycle: dict | None = None, editable_pages: list[str] | None = None,
                      own_pages: list[dict] | None = None, design_kit: dict | None = None,
                      multi_file: bool = False) -> RevisionResult:
    """에디터 → 검수 반려 루프. 에디터가 후보(`editable_pages`) 중 고른 파일 1개만 검수로 넘긴다.

    `files` 는 후보 파일들의 현재 내용(에디터가 어느 파일을 고를지 판단하고 diff를 쓰는 근거)이다.
    `diagnosis` 는 플래너의 2필드(`question_analysis`·`gaps`), `cause_type` 은 Python 이 정한 원인 유형이다.
    """
    editable = [norm_path(f) for f in (editable_pages if editable_pages is not None else list(files))]
    violations: list[Violation] | None = None
    attempts: list[dict] = []
    history: list[dict] = []  # 반려된 시도 전부(누적) — 에디터에게만 넘긴다. 검수자는 이 목록을 보지 않는다.
    patches: PatchSet | None = None
    target_file = ""
    for attempt in range(max_rejections + 1):
        res = editor.run(diagnosis=diagnosis, cause_type=cause_type, editable_pages=editable, files=files,
                         brand_facts=brand_facts, edit_rules=edit_rules, own_pages=own_pages, violations=violations,
                         revision_history=history or None, design_kit=design_kit, multi_file=multi_file,
                         competitor_page=competitor_page, target=target, previous_cycle=previous_cycle)
        target_file = res.target_file
        patches = PatchSet(patches=res.patches)
        scope = _scope_violations(patches, editable)
        if scope:
            decision, patched = GateDecision(decision="FAIL", violations=scope), {}
        else:
            decision, patched = verifier.review(files, patches, brand_facts, site_profile, edit_rules,
                                                strict_omission_check, design_kit)
        attempts.append({"attempt": attempt + 1, "target_file": target_file, "patches": patches.model_dump(),
                         "gate": decision.model_dump()})
        if decision.decision == "PASS":
            return RevisionResult("PASS", attempt, patches, patched, attempts, target_file)
        violations = decision.violations
        history.append(rejected_attempt(attempt + 1, target_file, patches, decision))
    return RevisionResult("FAIL", max_rejections, patches, {}, attempts, target_file)


def rejected_attempt(number: int, target_file: str, patches: PatchSet, decision: GateDecision) -> dict:
    """반려된 시도 1건을 에디터에게 돌려줄 형태로 줄인다: 무엇을 냈고(패치) 왜 반려됐는지(위반).

    직전 위반만 넘기면 2차 반려를 고치다가 1차에서 지적된 문제를 다시 넣는 일이 생긴다 — 시도마다 쌓아 전부 넘긴다.
    근거 대조표(`checks`)의 통과 항목은 넘기지 않는다(고칠 대상이 아니다).
    """
    return {"attempt": number, "target_file": target_file,
            "patches": [{"file": p.file, "diff": p.diff, "rationale": p.rationale,
                         "applied_techniques": list(p.applied_techniques)} for p in patches.patches],
            "violations": [v.model_dump() for v in decision.violations]}


KST = timezone(timedelta(hours=9))


def applied_technique_ids(patches: list[dict] | None) -> list[str]:
    """패치 목록에서 실제로 적용된 GEO 기법 ID를 나온 순서대로 중복 없이 모은다(보고서·기록·다음 주 쿨다운 입력)."""
    out: list[str] = []
    for p in patches or []:
        for t in (p or {}).get("applied_techniques") or []:
            if t and t not in out:
                out.append(str(t))
    return out


def trace_name(now: datetime | None = None) -> str:
    """주간 실행 기록 파일명. 서버 시간대와 무관하게 KST(collector.storage.weekly_since 가 KST로 읽는다)."""
    return (now or datetime.now(KST)).astimezone(KST).strftime("cycle_%Y%m%d_%H%M%S.json")


def _write_weekly_report(trace_dir: Path, name: str, result: dict, brand: str) -> Path:
    """주간 진단·경쟁 비교·수정·검수 결과를 비전문가도 10초 만에 읽을 수 있는 보고서로 아카이빙한다.

    형식은 고정: 1) 성적표 → 2) 이번 주 진단·경쟁 비교·수정·검수(2-1~2-4) → 3) 배포 기록.
    대시보드는 이 파일을 그대로 보여준다(`collector.daily_sync.onboarding_context`).
    """
    parts = trace_dir.parts
    if len(parts) >= 3 and parts[-1] == "traces" and parts[-3] == "data":
        out_dir = Path(*parts[:-3]) / "reports" / "weekly" / parts[-2]
    else:
        out_dir = trace_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = name.removeprefix("cycle_").removesuffix(".json")
    md_path = out_dir / f"{stamp}.md"
    md_path.write_text("\n".join(weekly_report_md(result, brand, stamp)) + "\n", encoding="utf-8")
    return md_path


CAUSE_MD = {"geo_index": "검색·인용 노출 부족", "content_gap": "추천 근거 내용 부족"}
REASON_MD = {"most_recommended": "추천형 카테고리 · 실제 1순위로 추천된 병원 페이지",
             "most_cited": "인용형 카테고리 · 가장 많이 인용된 1등 페이지",
             "most_cited_fallback_for_recommendation": "추천형 카테고리 · 추천 병원 페이지 미수집 → 추천 근거 페이지로 대체"}
STATUS_MD = {"published": "실제 반영 완료", "dry_run": "미리보기(미반영)", "rejected": "검수 반려(미반영)",
             "no_plan": "수정 파일 선택 실패(미반영)", "publish_failed": "반영 실패"}
# 원인 유형(`cause_type`)이 곧 편집 방향이다 — `geo_index` = HTML·스키마 구조, `content_gap` = 의료 정보·근거 내용.
MODE_MD = {"geo_index": "HTML·스키마 구조 보강", "content_gap": "의료 정보·근거 내용 보강"}
MODE_SHORT = {"geo_index": "geo_index(구조·태그)", "content_gap": "content_gap(내용 보강)"}
DECISION_MD = {"PASS": "통과", "FAIL": "반려"}
PAGE_KIND_MD = {"clinic": "병원 페이지(clinic) — 구조·레이아웃을 비교 대상으로 읽음",
                "reference": "논문·의료기사(reference) — 의료 내용·근거를 확인해 인용할 출처로 읽음"}


def _stats_md(stats: dict | None) -> str:
    st = stats or {}
    return (f"소제목 {st.get('headings', 0)} · 표 {st.get('tables', 0)} · FAQ {st.get('faq_questions', 0)} · "
            f"본문 {int(st.get('text_length', 0)):,}자")


def _gate_feedback_md(attempts: list[dict]) -> list[str]:
    """시도별 검수 피드백: 반려 사유(위반 항목)와 최종 판정."""
    out: list[str] = []
    if not attempts:
        return ["  - 검수 기록 없음(패치 생성 전 중단)"]
    for a in attempts:
        gate = a.get("gate") or {}
        vs = gate.get("violations") or []
        label = f"{a.get('attempt')}차"
        if gate.get("decision") == "PASS" and not vs:
            out.append(f"  - {label}: 통과 — 지적 사항 없음")
            continue
        reasons = "; ".join(f"`{v.get('file', '*')}` {v.get('reason') or v.get('detail', '')}".strip() for v in vs) \
            or "사유 없이 반려"
        out.append(f"  - {label}: 반려 — {reasons[:800]}")
    return out


def _planner_parts(result: dict) -> tuple[dict, list[dict]]:
    """실행 기록에서 플래너 분석과 그때 고른 수정 파일을 꺼낸다(이전 기록 호환).

    현재 기록은 `planner` 가 곧 분석(`cause_type`·`question_analysis`·`gaps`)이고,
    수정 파일은 `target_file`(또는 패치에 적힌 파일)이다. 그 이전 기록은 `planner.diagnosis`/`diagnosis` 를 읽는다.
    """
    planner = result.get("planner") or {}
    diagnosis = planner if any(planner.get(k) for k in ("cause_type", "question_analysis", "diagnosis_summary")) \
        else (planner.get("diagnosis") or result.get("diagnosis") or {})
    target_file = result.get("target_file") or ""
    if not target_file:
        last = (result.get("attempts") or [{}])[-1]
        target_file = last.get("target_file") or next((p.get("file") for p in
                                                       (last.get("patches") or {}).get("patches") or [] if p.get("file")), "")
    if not target_file:  # 예전 기록: plan.priority_targets 에 파일이 있다
        targets = ((planner.get("plan") or result.get("plan") or {}).get("priority_targets") or [])
        target_file = next((t.get("file") for t in targets if t.get("file")), "")
    return diagnosis, [{"file": target_file}] if target_file else []


def weekly_report_md(result: dict, brand: str, stamp: str = "") -> list[str]:
    """주간 보고서 본문(고정 3섹션 · 2섹션은 4단계 이름). 테스트·대시보드·아카이브 공용."""
    when = f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]} {stamp[9:11]}:{stamp[11:13]}" if len(stamp) >= 13 else stamp
    scorecard = [r for r in (result.get("scorecard") or []) if isinstance(r, dict)]
    target = result.get("target") or {}
    tkey = (target.get("keyword"), target.get("category"))
    diagnosis, plan_targets = _planner_parts(result)
    attempts = result.get("attempts") or []
    last = attempts[-1] if attempts else {}
    patches = (last.get("patches") or {}).get("patches") or []
    page = result.get("competitor_page") or {}
    evidence = result.get("evidence") or []
    pub = result.get("publish") or {}

    status_md = STATUS_MD.get(result.get("status"), result.get("status") or "-")
    rejected_n = f" · 반려 {result.get('rejections', 0)}회"
    result_line = (status_md + rejected_n if result.get("status") in ("rejected", "no_plan")
                   else f"{status_md} (검수 {DECISION_MD.get(result.get('decision'), result.get('decision') or '-')}, "
                        f"반려 {result.get('rejections', 0)}회)")
    lines = [f"# 주간 GEO 보고서 — {brand}" + (f" ({when})" if when else ""), "",
             f"- **진행 결과**: {result_line}",
             f"- **테스트 횟수**: 최근 ChatGPT 대화 {result.get('data_samples', 0)}회"]
    lines.append(f"- **이번 주 공략 카테고리**: `{target.get('keyword')} / {target.get('category')}`" if target
                 else "- **이번 주 공략 카테고리**: 없음(성적표에 테스트된 카테고리가 없음)")

    # ---- 1. 현재 성적표
    lines += ["", "## 1. 현재 성적표", "",
              "| 키워드 | 카테고리 | 테스트 횟수 | 인용률 | 추천률 | 이번 주 |",
              "| --- | --- | ---: | ---: | ---: | --- |"]
    for r in scorecard:
        mark = "▶ 공략" if tkey == (r.get("keyword"), r.get("category")) else ""
        lines.append(f"| {r.get('keyword')} | {r.get('category')} | {int(r.get('n') or 0)} | "
                     f"{_pct(r.get('citation_rate'))} | {_pct(r.get('recommendation_rate'))} | {mark} |")
    if not scorecard:
        lines.append("| – | – | – | – | – | 테스트 없음 |")
    if target:
        lines += ["", "▶ = 이번 주 공략 카테고리"]

    # ---- 2. 이번 주 작업 — 플래너 · 웹 서처 · 에디터 · 검수
    lines += ["", "## 2. 이번 주 작업 — 플래너 · 웹 서처 · 에디터 · 검수", ""]
    if "llm_models" in result:  # 어떤 모델로 돌았는지(나중에 결과를 비교할 때 필요)
        lines += [f"- **사용 모델**: {', '.join(result['llm_models']) or '확인 못 함(Claude Code 기본 모델)'}"]
    if (result.get("design_check") or {}).get("problem"):
        lines += [f"- **⚠ 디자인 검사 제한**: {result['design_check']['problem']}"]
    if lines[-1]:
        lines.append("")
    lines += ["### 2-1. 플래너 (질문 분석 · 격차)"]
    if target:
        intent_md = {"most_recommended": "추천형", "most_cited": "인용형"}.get(target.get("intent"),
                                                                       target.get("intent") or "-")
        lines += [f"- **공략 카테고리**: `{target.get('keyword')} / {target.get('category')}` "
                  f"(질문 유형 {intent_md} · 근거 {target.get('intent_basis') or '-'})"]
        if target.get("target_question"):  # 공략 질문 1개(질문별 성적이 없을 때는 목록 첫 질문)
            qs = target.get("target_question_stats") or {}
            if qs:
                lines.append(f"- **공략 질문**: {target['target_question']} "
                             f"(인용 {_pct(qs.get('citation_rate'))}, 추천 {_pct(qs.get('recommendation_rate'))}, "
                             f"테스트 {int(qs.get('n') or 0)}회)")
            else:
                lines.append(f"- **공략 질문**: {target['target_question']} "
                             f"(질문 단위 표본 없음 — 카테고리 기준 인용 {_pct(target.get('citation_rate'))}·"
                             f"추천 {_pct(target.get('recommendation_rate'))})")
        if target.get("followups"):  # 질문은 묶음으로 측정된다 — 진단이 본 후속 질문을 함께 남긴다
            lines.append("- **후속 질문(같은 대화)**: " + " / ".join(str(f) for f in target["followups"]))
        lines.append(f"- **이유**: {target.get('rationale') or '-'}")
        if result.get("target_page"):  # 이 질문의 답이 있어야 하는 페이지(질문 에이전트가 짝지어 둔 표)
            pm = result.get("page_mapping") or {}
            how = {"agent": "질문 에이전트 지정", "manual": "사람이 지정", "fallback": "임시 지정(다음 실행에서 다시 짝지음)"}.get(
                pm.get("source"), "카테고리 담당 페이지" if not pm else "")
            lines.append(f"- **담당 페이지**: `{result['target_page']}`" + (f" ({how})" if how else "")
                         + (f" — {pm['reason']}" if pm.get("reason") else ""))
        if result.get("edit_scope"):
            where = ("사이트 전체 — " + ", ".join(f"`{f}`" for f in result.get("editable_candidates") or [])
                     if result["edit_scope"] == "site" else "담당 페이지 1개")
            lines.append(f"- **수정 범위**: {where} · {result.get('edit_scope_basis') or ''}".rstrip(" ·"))
        cause = diagnosis.get("cause_type")
        lines.append(f"- **진단 원인**: {CAUSE_MD.get(cause, cause or '-')}"
                     + (f" (`{cause}`)" if cause else ""))
        if result.get("cause_type_basis"):  # 최종 원인 유형을 그렇게 정한 근거(격차 유형 분포·연속 실패)
            lines.append(f"- **원인 판정 근거**: {result['cause_type_basis']}")
        if diagnosis.get("question_analysis"):
            lines.append(f"- **질문 분석**: {diagnosis['question_analysis']}")
        gaps = [str(g) for g in (diagnosis.get("gaps") or [])]
        if gaps:
            lines.append("- **부족한 것(격차)**:")
            lines += [f"  - {g}" for g in gaps]
        # 1등 경쟁 페이지 = 이번 주 진단의 비교 대상 (플래너가 이것과 우리 페이지를 같은 기준으로 비교했다)
        if page:
            lines.append(f"- **비교 대상(1등 경쟁 페이지)**: {page.get('title') or page.get('url')} — "
                         f"{REASON_MD.get(page.get('selection_reason'), page.get('selection_reason') or '')}")
            lines.append(f"  - URL: {page.get('url')}")
            lines.append(f"  - 구분: {PAGE_KIND_MD.get(page.get('page_kind'), page.get('page_kind') or '병원 페이지(clinic)')}")
            if page.get("selection_scope") == "question":
                lines.append(f"  - 선정 범위: 공략 질문 \"{page.get('question')}\"에서 1등인 페이지")
            elif target.get("target_question"):
                lines.append(f"  - 선정 범위: 카테고리 1등 페이지 — 공략 질문 \"{target.get('target_question')}\"에 쌓인 경쟁 페이지가 없어 대체")
            elif page.get("selection_scope") == "category":
                lines.append("  - 선정 범위: 카테고리 1등 페이지")
            lines.append(f"  - 구조: {_stats_md(page.get('stats'))}")
            if page.get("note"):
                lines.append(f"  - 선정 사유: {page['note']}")
        else:
            lines.append(f"- **경쟁 페이지 없음**: {result.get('competitor_note') or '이번 주 수집 데이터에서 이 카테고리의 경쟁 URL을 찾지 못했습니다.'}")
            lines.append("  - 다른 카테고리 페이지로 대체하지 않고, 이번 주는 우리 페이지와 성적표만으로 수정했습니다.")
        prev = result.get("previous_cycle") or {}
        if prev.get("summary"):
            lines.append(f"- **지난주 변경 효과(닫힌 피드백)**: {prev['summary']}")
    else:
        lines.append("- 공략 카테고리를 정하지 못했습니다(성적표 비어 있음).")

    # ---- 2-2. 웹 서처 — 추가 검색이 필요했는지 스스로 판단한 결과
    lines += ["", "### 2-2. 웹 서처 (외부 근거 판단)"]
    web = result.get("web_search") or {}
    ids = ", ".join(e.get("fact_id", "") for e in evidence) or "없음"
    if (result.get("web_search_skipped") or (web and not web.get("ran"))) and web.get("gaps_needing_facts") == 0 \
            and "새 사실" in str(web.get("skip_reason") or ""):
        lines.append("- **판단**: 생략 — 새 사실이 필요한 격차가 없어 외부 근거 검색이 필요 없음")
    elif result.get("web_search_skipped") or (web and not web.get("ran")):
        lines.append("- **판단**: 생략 — `geo_index`(검색·색인·구조) 수정만이라 외부 근거 검색이 필요 없음")
    elif web.get("search_needed"):
        lines.append(f"- **판단**: 추가 웹 검색 수행 — 확인된 근거 {len(evidence)}건({ids})")
    else:
        lines.append("- **판단**: 추가 웹 검색 불필요 — 이미 가진 검증 팩트·참고 페이지 본문으로 격차를 메울 수 있음"
                     + (f" (근거 {len(evidence)}건: {ids})" if evidence else " (새 근거 0건)"))
    if web.get("reason"):
        lines.append(f"- **판단 근거**: {web['reason']}")
    ref = result.get("reference_page") or {}
    if ref.get("used"):
        lines.append(f"- **참고 페이지 직접 사용**: {ref.get('title') or ref.get('url')} ({ref.get('url')}) — "
                     "이미 받아 둔 본문을 근거로 쓰고 중복 웹 검색을 하지 않음")
    elif ref:
        lines.append(f"- **참고 페이지 본문 미확보**: {ref.get('url')} — {ref.get('reason') or '차단·reCAPTCHA'}"
                     " → 평소처럼 웹 검색·열기로 근거 수집")

    lines += ["", "### 2-3. 에디터 (수정 내역)"]
    cause = diagnosis.get("cause_type") or ""
    if plan_targets:
        for t in plan_targets:
            lines.append(f"- **수정 파일**: `{t.get('file')}` · {MODE_MD.get(cause, cause or '-')}"
                         + (f" (`{cause}`)" if cause else ""))
        for p in patches:
            lines.append(f"- **패치 근거 (`{p.get('file')}`)**: {(p.get('rationale') or p.get('reason') or '패치 생성').strip()}")
        applied = result.get("applied_techniques") or applied_technique_ids(patches)
        if applied:
            lines.append(f"- **적용한 GEO 기법**: {', '.join(technique_label(t) for t in applied)}")
        if not patches:
            lines.append("- 패치 결과 없음(검수에서 채택된 변경 없음)")
    else:
        lines.append("- 수정 대상 없음")
        if result.get("editor_note"):
            lines.append(f"- **사유**: {result['editor_note']}")

    gate_decision = last.get("gate", {}).get("decision") or result.get("decision") or "-"
    lines += ["", "### 2-4. 검수 (Verifier)",
              f"- **판정**: {DECISION_MD.get(gate_decision, gate_decision)} ({gate_decision}) · "
              f"반려 {result.get('rejections', 0)}회", "- **검수 피드백**:", *_gate_feedback_md(attempts)]

    # ---- 3. 배포 기록
    if result.get("new_page_suggestions"):  # 질문과 잘 맞는 페이지가 없는 경우 — 만들지는 사람이 정한다
        lines += ["", "### 2-5. 새 페이지 제안 (사람이 정할 것)", "",
                  "아래 질문은 딱 맞는 페이지가 없어 가장 가까운 페이지를 담당으로 두었습니다. 새 페이지를 만들지는 "
                  "사람이 정합니다 — 만들면 `question_pages.json` 의 그 줄을 지우거나 고치세요(다음 실행에서 다시 짝짓습니다).",
                  "", "| 카테고리 | 질문 | 지금 담당 페이지 | 제안 |", "|---|---|---|---|"]
        for sgg in result["new_page_suggestions"]:
            lines.append(f"| {sgg.get('category') or '-'} | {sgg.get('question') or '-'} | `{sgg.get('page') or '-'}` | "
                         f"{sgg.get('new_page_suggestion') or sgg.get('reason') or '-'} |")
    lines += ["", "## 3. 배포 기록"]
    if pub:
        if pub.get("mode") == "dry_run":
            lines.append("- **미리보기만 생성**(서버 반영 안 함) — 커밋·업로드 없음")
        else:
            lines.append(f"- 커밋 `{pub.get('commit') or '없음'}` · 배포 성공 `{pub.get('ok')}` · 모드 `{pub.get('mode')}`")
        if pub.get("uploaded"):
            lines.append(f"- 업로드 {len(pub['uploaded'])}건")
        if pub.get("health"):
            lines.append("- 헬스체크: " + ", ".join(f"`{u}` {s}" for u, s in pub["health"].items()))
    elif result.get("status") == "no_plan":
        lines.append("- 배포하지 않음(수정할 파일을 고르지 못해 편집 없음)")
    elif result.get("decision") != "PASS":
        lines.append("- 배포하지 않음(검수 반려 — 사람 확인 필요)")
    else:
        lines.append("- 배포 기록 없음")
    return lines


def _manual_items(config_dir: Path) -> dict:
    """manual_queries.json(키워드 → 카테고리 → 질문 목록)을 키워드별 dict로 읽는다."""
    mpath = config_dir / "manual_queries.json"
    if not mpath.exists():
        return {}
    try:
        raw = json.loads(mpath.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {str(k): v for k, v in raw.items() if isinstance(v, dict)}


def _existing_categories(old: list[dict], brand: str, keyword: str) -> list[dict]:
    """기존 queries.json 에서 이 브랜드·키워드의 카테고리(고정 체계)만 꺼낸다."""
    for qs in old:
        if qs.get("brand") == brand and str(qs.get("keyword", "")).casefold() == keyword.casefold():
            return [c for c in qs.get("categories", []) if isinstance(c, dict)]
    return []


def _suggested_followups(data_dir: str | Path | None, now: datetime, keywords: list[str], days: int = 30) -> dict[str, list[dict]]:
    """data/{site_id}/geo.db 의 최근 30일 후속 질문 빈도. DB가 없으면(첫 달) 빈 목록으로 진행."""
    if not data_dir:
        return {}
    db = Path(data_dir) / "geo.db"
    if not db.exists():
        return {}
    from collector import storage

    since = (now - timedelta(days=days)).isoformat(timespec="seconds")
    conn = storage.connect(db)
    try:
        return {kw: storage.top_suggested_followups(conn, since, keyword=kw, limit=20) for kw in keywords}
    except Exception as e:  # 수집 DB가 깨져도 질문 갱신은 계속(후속 질문 입력만 비운다)
        print(f"    geo.db 후속 질문 집계 실패 → 입력 없이 진행: {e}", flush=True)
        return {kw: [] for kw in keywords}
    finally:
        conn.close()


# ------------------------------------------------ 질문 탐색 리포트 파일(사이트별 섹션 합치기)
# 여러 사이트가 reports/discover/ 한 폴더를 같이 쓰므로 같은 날짜 문서 안에
# `<!-- discover: <사이트> | <키워드> -->` 표시로 섹션을 나눠 서로 덮어쓰지 않게 한다.
DISCOVER_SECTION = re.compile(r"^<!-- discover: (?P<site>.*?) \| (?P<keyword>.*?) -->$", re.M)


def site_id_of(config_dir: str | Path) -> str:
    """config/sites/<사이트> 구조면 사이트 id, 아니면 빈 문자열(단일 사이트·임시 config)."""
    parts = Path(config_dir).parts
    return parts[-1] if len(parts) >= 2 and parts[-2] == "sites" else ""


def _discover_doc(text: str) -> tuple[str, dict[tuple[str, str], str]]:
    """날짜별 discover 문서 → (머리말, {(사이트, 키워드): 본문})."""
    marks = list(DISCOVER_SECTION.finditer(text))
    if not marks:
        return text.strip("\n"), {}
    head = text[:marks[0].start()].strip("\n")
    out: dict[tuple[str, str], str] = {}
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        out[(m.group("site"), m.group("keyword"))] = text[m.end():end].strip("\n")
    return head, out


def upsert_discover_section(path: str | Path, site: str, keyword: str, body: str) -> Path:
    """같은 날짜 문서에 사이트·키워드 섹션을 넣거나 교체한다(같은 실행의 다른 사이트 리포트는 남긴다)."""
    p = Path(path)
    head, sections = _discover_doc(p.read_text(encoding="utf-8")) if p.exists() else ("", {})
    sections[(site, keyword)] = body.strip("\n")
    day = p.stem.rsplit("_", 1)[-1]
    head = head or (f"# 월간 질문 탐색 리포트 · {day[:4]}-{day[4:6]}-{day[6:8]}" if len(day) == 8 else p.stem)
    chunks = [head] + [f"<!-- discover: {s} | {k} -->\n{b}" for (s, k), b in sections.items()]
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n\n".join(chunks) + "\n", encoding="utf-8")
    return p


def backup_queries(path: str | Path, dest_dir: str | Path | None = None, *, now: datetime | None = None) -> Path | None:
    """queries.json 을 덮어쓰기 전에 날짜별 백업을 남긴다(지난달 질문 목록을 잃지 않도록).

    같은 날 이미 백업이 있으면 그대로 둔다(그날 첫 상태 = 이번 재생성 전 목록).
    반환: 백업 파일 경로(원본이 없으면 None). 기본 위치는 queries.json 옆 `backups/queries_YYYYMMDD.json`(git 제외).
    """
    src = Path(path)
    if not src.exists():
        return None
    dest = Path(dest_dir or src.parent / "backups") / f"queries_{(now or datetime.now(KST)):%Y%m%d}.json"
    if dest.exists():
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dest)
    return dest


def previous_cycle_targets(trace_dir: str | Path | None, limit: int = 8) -> list[dict]:
    """지난 주간 사이클에서 공략한 (keyword, category) 목록 — 최근 주가 앞. 이번 주 카테고리 선정의 동률 기준."""
    if not trace_dir:
        return []
    out: list[dict] = []
    for f in sorted(Path(trace_dir).glob("cycle_*.json"), reverse=True):
        if len(out) >= limit:
            break
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        t = d.get("target") or {}
        if t.get("keyword") and t.get("category"):
            out.append({"keyword": t["keyword"], "category": t["category"], "at": f.stem[6:]})
    return out


def site_scope_tried(trace_dir: str | Path | None, keyword: str, limit: int = 12) -> bool:
    """그 키워드로 '사이트 전체 검토'(메인·llms.txt·sitemap.xml)를 이미 해 본 적이 있는가(최근 기록 기준)."""
    if not trace_dir:
        return False
    for f in sorted(Path(trace_dir).glob("cycle_*.json"), reverse=True)[:limit]:
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if d.get("edit_scope") == "site" and (d.get("target") or {}).get("keyword") == keyword:
            return True
    return False


# 효과를 판정할 최소 테스트 횟수. 이보다 적으면 세션 1건이 비율을 20%p 넘게 움직여 방향을 읽을 수 없다
# — `no_sample`(판정 보류)로 두고, 원인 유형 뒤집기·기법 쿨다운의 근거로 쓰지 않는다.
MIN_EFFECT_SAMPLE = 5
INEFFECTIVE = ("flat", "down")


def _effect_records(files: list[Path]) -> list[dict]:
    """지난 실행 기록들에 남은 '그 전 사이클의 효과'를 시간순(오래된 것 → 최근)으로 모은다.

    각 실행 기록의 `previous_cycle` 은 그 실행 시점에 본 직전 배포 사이클의 효과다. 같은 사이클(`at`)이 여러
    기록에 나오면 가장 나중에 본 값(표본이 더 쌓인 뒤)을 쓴다. 기법별 쿨다운 계산의 입력이다.
    """
    seen: dict[str, dict] = {}
    for f in sorted(files):
        try:
            pc = (json.loads(f.read_text(encoding="utf-8")) or {}).get("previous_cycle") or {}
        except (OSError, ValueError):
            continue
        if pc.get("at") and pc.get("effect") in ("up", *INEFFECTIVE):
            seen[str(pc["at"])] = {"at": str(pc["at"]), "effect": pc["effect"],
                                   "applied_techniques": list(pc.get("applied_techniques") or [])}
    return [seen[k] for k in sorted(seen)]


def _rate_of(summary: list[dict] | None, key: tuple[str, str]) -> dict | None:
    for s in summary or []:
        if (s.get("keyword"), s.get("category")) == key:
            return {"citation_rate": float(s.get("citation_rate") or 0),
                    "recommendation_rate": float(s.get("recommendation_rate") or 0),
                    "n": int(s.get("n") or 0)}
    return None


def previous_cycle_result(trace_dir: str | Path | None, summary: list[dict] | None,
                          now: datetime | None = None) -> dict | None:
    """직전 **배포된** 주간 사이클의 공략 카테고리를 이번 주 성적표와 비교한다(닫힌 피드백 루프).

    지난주에 무엇을(어느 카테고리·어떤 원인 유형(`cause_type`)·어떤 파일) 고쳤고 그 뒤 인용률·추천률이 어떻게
    움직였는지를 넘겨, 같은 원인이 안 통했으면 Step 0 이 원인 유형을 뒤집고(`planner.cause_type_of`) 에디터가
    다른 각도를 잡게 한다. `summary`는 이번 주 성적표.

    주 1회 표본은 잡음이 커서 한 번의 결과로는 방향을 바꾸지 않는다:
    - 이번 주 그 카테고리 테스트가 `MIN_EFFECT_SAMPLE`회 미만이면 `effect` 는 `no_sample`(판정 보류).
    - `ineffective_streak`: 같은 대상이 연속으로 `flat`/`down` 이었던 횟수. `FLIP_STREAK`(2) 이상일 때만 원인 유형을 뒤집는다.
    - `cooldown_techniques`: 그 기법을 쓴 최근 두 사이클이 연속으로 효과 없던 기법(`editor_techniques.technique_cooldowns`).
    """
    if not trace_dir:
        return None
    now = now or datetime.now(KST)
    trace_files = sorted(Path(trace_dir).glob("cycle_*.json"), reverse=True)
    for f in trace_files:
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        t = d.get("target") or {}
        if d.get("status") != "published" or not (t.get("keyword") and t.get("category")):
            continue
        key = (t["keyword"], t["category"])
        # 그때의 지표: 4단계 기록은 `scorecard`, 이전 기록은 `diagnosis.weaknesses` 에서 꺼낸다(호환)
        before = (_rate_of(d.get("scorecard"), key)
                  or _rate_of((d.get("diagnosis") or {}).get("weaknesses"), key)
                  or {"citation_rate": t.get("citation_rate"), "recommendation_rate": t.get("recommendation_rate")})
        current = _rate_of(summary, key)
        planner = d.get("planner") or {}
        # 그때의 원인 유형(4단계 이전 기록은 diagnosis.cause_type 또는 weaknesses[0].cause_type)과 
        # 수정 파일(예전 기록은 plan.priority_targets)
        weaknesses = (planner.get("diagnosis") or d.get("diagnosis") or {}).get("weaknesses") or []
        cause = planner.get("cause_type") or (planner.get("diagnosis") or {}).get("cause_type") \
            or (d.get("diagnosis") or {}).get("cause_type") \
            or next((w.get("cause_type") for w in weaknesses if w.get("cause_type")), "")
        targets = ((planner.get("plan") or d.get("plan") or {}).get("priority_targets") or [])
        last_attempt = (d.get("attempts") or [{}])[-1]
        files = next((c for c in (
            [d["target_file"]] if d.get("target_file") else [],
            [last_attempt["target_file"]] if last_attempt.get("target_file") else [],
            [x.get("file") for x in targets if x.get("file")],
            sorted({p.get("file") for p in (last_attempt.get("patches") or {}).get("patches") or [] if p.get("file")}),
        ) if c), [])
        try:
            at = datetime.strptime(f.stem[6:], "%Y%m%d_%H%M%S").replace(tzinfo=KST)
            days = max((now - at).days, 0)
            at_md = at.strftime("%Y-%m-%d %H:%M")
        except ValueError:
            days, at_md = None, ""
        delta = None
        if current and before:
            delta = {k: round(current[k] - float(before.get(k) or 0), 4) for k in ("citation_rate", "recommendation_rate")}
        low_sample = bool(current) and int(current.get("n") or 0) < MIN_EFFECT_SAMPLE
        if not current or low_sample:
            effect = "no_sample"
        elif delta and (delta["citation_rate"] > 0.0001 or delta["recommendation_rate"] > 0.0001):
            effect = "up"
        elif delta and (delta["citation_rate"] < -0.0001 or delta["recommendation_rate"] < -0.0001):
            effect = "down"
        else:
            effect = "flat"
        cause_md = MODE_SHORT.get(cause, cause or "-")
        # 그때 적용한 GEO 기법 — 다음 주 에디터 후보에서 효과 없던 기법을 빼는 Globe 식 쿨다운 입력
        applied = list(d.get("applied_techniques") or applied_technique_ids(last_attempt.get("patches", {}).get("patches")))
        tech_md = f" · 기법 {', '.join(applied)}" if applied else ""
        where = f"지난 사이클({at_md}" + (f", {days}일 전" if days is not None else "") + f")에서 `{t['keyword']} / {t['category']}` 카테고리를 " \
                f"{cause_md} 로 " + (", ".join(f"`{x}`" for x in files) or "(파일 없음)") + f" 수정·배포함{tech_md}"
        # 같은 대상이 몇 주 연속 효과가 없었는가 — 그 사이클을 돌릴 때 기록해 둔 '그 전 사이클' 값을 이어 센다.
        prior = d.get("previous_cycle") or {}
        prior_same = (prior.get("keyword"), prior.get("category")) == key and prior.get("effect") in INEFFECTIVE
        streak = 0
        if effect in INEFFECTIVE:
            streak = 1 + (max(int(prior.get("ineffective_streak") or 0), 1) if prior_same else 0)
        repeat = streak >= FLIP_STREAK
        # 기법 쿨다운: 지난 기록들 + 이번에 판정한 직전 사이클을 이어, 최근 두 번 연속 효과 없던 기법만 쉰다.
        records = [r for r in _effect_records(trace_files) if r["at"] != at_md]
        if effect in ("up", *INEFFECTIVE):
            records.append({"at": at_md, "effect": effect, "applied_techniques": applied})
        cooldown = technique_cooldowns(records)
        if effect == "no_sample" and low_sample:
            verdict = (f"이번 주 그 카테고리 테스트가 {int(current.get('n') or 0)}회뿐이라(최소 {MIN_EFFECT_SAMPLE}회) "
                       f"효과 판정을 보류")
        elif effect == "no_sample":
            verdict = "이번 주 테스트에 그 카테고리가 없어 효과를 확인할 수 없음"
        elif effect == "flat":
            verdict = (f"인용률 {_pct(before.get('citation_rate'))}→{_pct(current['citation_rate'])}, "
                       f"추천률 {_pct(before.get('recommendation_rate'))}→{_pct(current['recommendation_rate'])}로 변화 없음"
                       + (f" — {streak}주 연속 효과가 없어 이번 주 원인 유형(cause_type)을 뒤집어 다른 각도로 시도" if repeat
                          else " — 한 번의 결과라 우연일 수 있어 원인 유형은 그대로 두고 한 주 더 확인"))
        elif effect == "up":
            verdict = (f"인용률 {_pct(before.get('citation_rate'))}→{_pct(current['citation_rate'])}, "
                       f"추천률 {_pct(before.get('recommendation_rate'))}→{_pct(current['recommendation_rate'])}로 상승"
                       f" — 효과가 있었으니 같은 방향을 이어서 보강")
        else:
            verdict = (f"인용률 {_pct(before.get('citation_rate'))}→{_pct(current['citation_rate'])}, "
                       f"추천률 {_pct(before.get('recommendation_rate'))}→{_pct(current['recommendation_rate'])}로 하락"
                       + (f" — {streak}주 연속 효과가 없어 이번 주 원인 유형(cause_type)을 뒤집어 다른 각도로 시도" if repeat
                          else " — 한 번의 하락이라 우연일 수 있어 한 주 더 확인(연속되면 다른 각도로 전환)"))
        if cooldown:
            verdict += f" · 최근 두 번 연속 효과 없던 기법은 이번 주 후보에서 제외: {', '.join(cooldown)}"
        return {"at": at_md, "days_ago": days, "keyword": t["keyword"], "category": t["category"],
                "cause_type": cause, "files": files,
                "applied_techniques": applied,
                "ineffective_streak": streak, "cooldown_techniques": cooldown,
                "before": before, "current": current, "delta": delta, "effect": effect,
                "summary": f"{where} · {verdict}"}
    return None


def _pct(v) -> str:
    return f"{float(v or 0) * 100:.1f}%"


# 1등 페이지를 읽지 못했을 때(차단·빈 본문) 내려가 볼 순위 수 — 쓸 수 있는 첫 1건만 비교 대상으로 쓴다.
COMPETITOR_FALLBACKS = 3


def _trace_page(page: dict | None) -> dict | None:
    """실행 기록에 남길 경쟁 페이지 요약(본문 30,000자는 기록에 넣지 않는다 — 보고서에 쓰는 항목만)."""
    if not page:
        return None
    keep = ("label", "selection_reason", "intent", "intent_basis", "clinic", "url", "domain", "title", "stats", "note",
            "page_kind", "question", "selection_scope", "fallback_rank")
    return {k: page.get(k) for k in keep if page.get(k) not in (None, "", [], {})}


class GeoPipeline:
    def __init__(self, *, llm, config_dir: str | Path, repo, publisher,
                 summary_provider: Callable[[], tuple[list[dict], list[dict]]] | None = None,
                 window_provider: Callable[[], dict] | None = None,
                 question_provider: Callable[[], list[dict]] | None = None,
                 trace_dir: str | Path | None = None, strict_omission_check: bool = False, max_rejections: int = 2,
                 reports_dir: str | Path | None = None, page_fetcher=None):
        self.config_dir = Path(config_dir)
        self.repo, self.publisher, self.summary_provider = repo, publisher, summary_provider
        self.window_provider = window_provider  # 주간 테스트 현황(수집 공백 포함) 기록용
        self.question_provider = question_provider  # 질문별 성적(선택) — 공략 카테고리 안 가장 약한 질문 정조준
        self.page_fetcher = page_fetcher  # 경쟁 페이지 fetcher(테스트·교체용, 기본 http_fetch)
        self.trace_dir = Path(trace_dir) if trace_dir else None
        self.reports_dir = Path(reports_dir) if reports_dir else None  # 기본: 프로젝트 루트의 reports/
        self.strict_omission_check, self.max_rejections = strict_omission_check, max_rejections
        self.last_queries_backup: Path | None = None  # discover 직전 목록 백업 위치(로그·검토용)
        self.last_discover: dict[str, dict] = {}  # discover 키워드별 결과 요약(로그·테스트용)
        self.query_agent = QueryDiscoveryAgent(llm)          # 월 1회 질문 탐색(선형 주간 경로 밖)
        self.planner = PlannerAgent(llm)                     # Step 1: 원인 진단 + 수정 목표
        self.web_searcher = WebSearcherAgent(llm)            # Step 2: content 일 때만 근거 수집
        self.editor = EditorAgent(llm)                       # Step 3: 부분 diff 패치
        self.verifier = VerifierAgent(llm)                   # Step 4: 독립 검수

    def _cfg(self, name: str) -> dict:
        return json.loads((self.config_dir / name).read_text(encoding="utf-8"))

    def _query_sets(self) -> list[dict]:
        """`queries.json`(브랜드·키워드별 카테고리·질문) — 공략 질문을 질문 목록의 첫 질문으로 매길 때 쓴다.

        파일이 없거나 깨져도 사이클은 계속 돈다(공략 질문만 비고 카테고리 단위로 진단).
        """
        path = self.config_dir / "queries.json"
        if not path.exists():
            return []
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        return [q for q in raw if isinstance(q, dict)] if isinstance(raw, list) else []

    def _reports_dir(self) -> Path:
        if self.reports_dir:
            return self.reports_dir
        parts = self.config_dir.parts
        if len(parts) >= 3 and parts[-3:-1] == ("config", "sites"):  # config/sites/<사이트> → 프로젝트 루트/reports
            return Path(*parts[:-3]) / "reports"
        return self.config_dir.parent / "reports"

    def discover_queries(self, keywords: list[str] | None = None, brand: str | None = None,
                         site_summary: str | dict | None = None, data_dir: str | Path | None = None,
                         now: datetime | None = None) -> list[QuerySet]:
        """월간 질문 갱신. 카테고리는 고정하고 질문만 2개월 규칙으로 유지·추가·제거한다.

        - 기존 queries.json(스냅샷) + queries.history.json(월간 이력) + geo.db 최근 30일 후속 질문을
          QueryDiscoveryAgent 에 넘겨 제안을 받고, `query_tracking.reconcile` 로 규칙을 적용한다.
        - 결과는 queries.json · queries.meta.json(출처·변경·관찰 주제) · reports/discover/discover_YYYYMMDD.md 에 남긴다.
        brand·keywords를 주면 site_profile.json 없이도 동작(소스 레포 미연결 사이트용).
        다른 키워드의 기존 질문 세트는 유지하고, 이번 키워드만 교체한다.
        """
        if brand is None or keywords is None:
            profile = self._cfg("site_profile.json")
            brand, keywords = brand or profile["brand"], keywords or profile["keywords"]
        now = (now or datetime.now(KST)).astimezone(KST)
        month = month_str(now)
        ctx = site_summary if isinstance(site_summary, dict) else {kw: site_summary for kw in keywords}
        path = self.config_dir / "queries.json"
        old = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
        self.last_queries_backup = backup_queries(path) if path.exists() else None  # 덮어쓰기 전 보관
        hist_path = self.config_dir / HISTORY_FILE
        history = load_history(hist_path)
        manual = _manual_items(self.config_dir)
        suggested = _suggested_followups(data_dir, now, list(keywords))
        sets: list[QuerySet] = []
        self.last_discover = {}
        for kw in keywords:
            existing = _existing_categories(old, brand, kw)
            entry = history.setdefault(kw, {})
            manual_kw = next((v for k, v in manual.items() if k.casefold() == kw.casefold()), {})
            result = self.query_agent.run(brand, kw, ctx.get(kw), as_of=now.strftime("%Y-%m-%d"), existing=existing,
                                          history=history_payload(entry, month),
                                          suggested_followups_top=suggested.get(kw, []))
            proposal = [c.model_dump() for c in result.categories]
            observed = [t.model_dump() for t in result.observed_topics]
            sources = [s.model_dump() for s in result.checked_sources]
            cats, changes, notes = reconcile(existing=existing, proposal=proposal, manual=manual_kw, hist=entry,
                                             suggested=suggested.get(kw, []), observed=observed, month=month)
            qs = QuerySet(brand=brand, keyword=kw,
                          categories=[Category(name=c["name"], queries=[Query(**q) for q in c["queries"]])
                                      for c in cats])
            sets.append(qs)
            finals = [{"main": q["main"], "category": c["name"]} for c in cats for q in c["queries"]]
            update_history(entry, month=month, observed=observed, final_questions=finals,
                           proposed=[t for c in proposal for q in c.get("queries", [])
                                     for t in (q.get("main") or "", q.get("existing_ref") or "")], now=now)
            entry.setdefault("runs", []).append({"month": month, "questions": len(finals),
                                                 "kept": sum(c["action"] == "keep" for c in changes),
                                                 "added": sum(c["action"] == "add" for c in changes),
                                                 "removed": sum(c["action"] == "remove" for c in changes),
                                                 "checked_sources": len(sources)})
            entry["runs"] = entry["runs"][-24:]
            meta = getattr(self.query_agent.llm, "last_meta", {}) or {}
            report, site_report = self._write_discover_report(
                kw, now, render_report(brand=brand, keyword=kw, month=month, categories=cats, changes=changes,
                                       checked_sources=sources, observed=observed, suggested=suggested.get(kw, []),
                                       hist=entry, notes=notes, searches=meta.get("web_search_queries"),
                                       followup_top=suggested.get(kw, [])))
            self._write_discover_meta(kw, ctx.get(kw), result, sources, changes, observed, suggested.get(kw, []),
                                      entry, meta, now)
            self.last_discover[kw] = {"questions": len(finals), "changes": changes, "checked_sources": sources,
                                      "observed_topics": observed, "report": str(report),
                                      "site_report": str(site_report) if site_report else None, "notes": notes}
        save_history(hist_path, history)
        done = {s.keyword.casefold() for s in sets}
        keep = [q for q in old if q.get("brand") == brand and str(q.get("keyword", "")).casefold() not in done]
        self.config_dir.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(keep + [s.model_dump() for s in sets], ensure_ascii=False, indent=2), encoding="utf-8")
        self._map_new_questions([s.model_dump() for s in sets])
        return sets

    def _map_new_questions(self, query_sets: list[dict]) -> list[dict]:
        """질문을 만든 **뒤에** 새 질문마다 담당 페이지를 짝짓는다(질문 에이전트의 두 번째 호출).

        소스 레포가 연결되지 않았거나 사이트 설정이 없으면 건너뛴다 — 그때는 주간 실행이 처음 그 질문을 만날 때 짝짓는다.
        실패해도 질문 갱신 결과는 그대로 남는다.
        """
        if self.repo is None or not (self.config_dir / "site_profile.json").exists():
            return []
        try:
            profile = self._cfg("site_profile.json")
            contents = {f: self.repo.read(f) or "" for f in editable_files(profile)}
            _rows, added = ensure_question_pages(mapper=self.query_agent.map_pages, config_dir=self.config_dir,
                                                 contents=contents, questions=all_questions(query_sets),
                                                 category_pages=profile.get("category_pages"))
        except Exception as e:  # noqa: BLE001 — 짝짓기 실패가 월간 질문 갱신을 무효로 만들면 안 된다
            print(f"    질문별 담당 페이지 짝짓기 건너뜀({type(e).__name__}: {str(e)[:120]})", flush=True)
            return []
        if added:
            poor = sum(1 for a in added if a.get("fit") == "poor")
            print(f"    질문별 담당 페이지 {len(added)}건 지정(question_pages.json)"
                  + (f" · 잘 맞는 페이지가 없는 질문 {poor}건(주간 보고서에 새 페이지 제안으로 표시)" if poor else ""),
                  flush=True)
        return added

    def _write_discover_report(self, keyword: str, now: datetime, body: str) -> tuple[Path, Path | None]:
        """날짜별 discover 문서에 이 사이트·키워드 섹션을 합쳐 쓴다.

        같은 날 `skin-botox` 가 `re2omyd` 리포트를 덮어쓰지 않도록, 공용 `discover_YYYYMMDD.md` 안에
        사이트별 섹션을 나눠 두고 사이트별 파일(`{site}_discover_YYYYMMDD.md`)도 따로 남긴다.
        반환: (공용 문서, 사이트별 문서 | None)
        """
        folder = self._reports_dir() / "discover"
        site = site_id_of(self.config_dir)
        shared = upsert_discover_section(folder / f"discover_{now:%Y%m%d}.md", site, keyword, body)
        own = upsert_discover_section(folder / f"{site}_discover_{now:%Y%m%d}.md", site, keyword, body) if site else None
        return shared, own

    def _write_discover_meta(self, keyword: str, ctx, result, sources: list[dict], changes: list[dict],
                            observed: list[dict], suggested: list[dict], entry: dict, meta: dict,
                            now: datetime) -> None:
        """queries.meta.json: 어떤 출처를 봤고 무엇을 왜 바꿨는지 키워드별로 남긴다(투명성 리포트의 원본)."""
        log = self.config_dir / "queries.meta.json"
        old = json.loads(log.read_text(encoding="utf-8")) if log.exists() else {}
        old[keyword] = {"generated_at": now.isoformat(timespec="seconds"), "discover_context": ctx,
                        **meta, "checked_sources": sources, "followup_top": suggested, "changes": changes,
                        "observed_topics": observed,
                        "history": {"months": entry.get("months", []),
                                    "topics": len(entry.get("topics") or {}),
                                    "questions": len(entry.get("questions") or {})}}
        log.write_text(json.dumps(old, ensure_ascii=False, indent=2), encoding="utf-8")

    def _target_competitor_page(self, patterns: list[dict] | None, summary: list[dict] | None,
                                own_domains: list[str], target: dict) -> tuple[dict | None, str]:
        """이번 주 공략 카테고리(가능하면 공략 질문) **하나**의 1등 경쟁 페이지 **1건만** 끝까지(본문 30,000자) 읽는다.

        `target_question` 이 있으면 그 질문에서 1등인 페이지를 먼저 고르고, 그 질문에 쌓인 경쟁 URL이 없을 때만
        카테고리 1등 페이지로 대체한다(선정 메모·`selection_scope`로 기록).
        그 카테고리에 쓸 수 있는 URL이 없으면 다른 카테고리로 대체하지 않고 사유를 돌려준다(보고서에 그대로 적힌다).
        """
        key = (target["keyword"], target["category"])
        pattern = next((p for p in patterns or [] if (p.get("keyword"), p.get("category")) == key), None)
        if pattern is None:
            return None, f"이번 주 테스트에 `{key[0]} / {key[1]}` 카테고리의 경쟁사 패턴이 없음"
        chosen, notes = category_targets(pattern, summary=summary, brand_domains=own_domains,
                                        per_category=COMPETITOR_FALLBACKS,
                                        target_question=target.get("target_question"),
                                        followups=target.get("followups"),
                                        intent_override=((target["intent"], target.get("intent_basis") or "")
                                                         if target.get("intent_source") == "question" else None))
        if not chosen:
            # 질문 단위에서 못 찾아 카테고리로 내려갔는데 거기에도 없는 경우다 — "카테고리 1등으로 대체"라는
            # 중간 메모를 그대로 내보내면 대체에 성공한 것처럼 읽히므로, 실제 결과를 적는다.
            own_only = next((n for n in notes if "우리 도메인" in n), "")
            if own_only:
                reason = own_only
            elif target.get("target_question"):
                reason = ("공략 질문에도, 이 카테고리 전체에도 인용·추천된 다른 페이지가 수집되지 않음"
                          "(ChatGPT가 이 질문들에 웹 출처 없이 답했거나, 출처 기록이 남지 않았을 수 있음)")
            else:
                reason = "이 카테고리에서 인용된 URL 자체가 수집되지 않음"
            return None, f"`{key[0]} / {key[1]}` 카테고리에 쓸 수 있는 경쟁 URL 없음 — {reason}"
        # 1등부터 한 건씩 읽는다. 차단 화면·빈 본문이면 그 페이지를 비교 대상으로 쓰지 않고 다음 순위를 읽는다
        # (수집 실패한 페이지와 비교하면 플래너가 없는 내용을 근거로 격차를 쓴다). 쓸 수 있는 1건에서 멈춘다.
        skipped: list[str] = []
        for rank, cand in enumerate(chosen, start=1):
            pages = fetch_competitor_pages(targets=[cand], fetcher=self.page_fetcher, max_text=30000)
            ok, why = page_usable(pages[0] if pages else None)
            if ok:
                page = pages[0]
                if skipped:
                    page["note"] = (f"{page.get('note') or ''} · {rank}순위 페이지로 대체 — 앞 순위 수집 실패: "
                                    + "; ".join(skipped)).strip(" ·")
                    page["fallback_rank"] = rank
                return page, ""
            skipped.append(f"{cand['url']} ({why})")
        return None, (f"`{key[0]} / {key[1]}` 카테고리 상위 {len(chosen)}개 페이지를 모두 읽지 못함"
                      f"(접속 실패·차단) — 경쟁 페이지 비교 없이 진행: " + "; ".join(skipped))

    def _question_page(self, profile: dict, target: dict, contents: dict[str, str]) -> tuple[dict | None, list[dict]]:
        """(공략 질문의 담당 페이지 줄, 이 키워드에서 새 페이지가 제안된 질문들).

        담당 페이지가 아직 없는 질문은 여기서 질문 에이전트의 짝짓기 호출로 채운다(이 키워드의 질문을 한 번에).
        짝짓기가 실패해도 가장 가까운 페이지로 채워지므로 사이클은 멈추지 않는다.
        """
        kw, question = target.get("keyword") or "", str(target.get("target_question") or "").strip()
        if not question:
            return None, []
        questions = all_questions(self._query_sets(), kw)
        questions.append({"keyword": kw, "category": target.get("category") or "", "question": question,
                          "followups": target.get("followups") or []})
        rows, added = ensure_question_pages(mapper=self.query_agent.map_pages, config_dir=self.config_dir,
                                            contents=contents, questions=questions,
                                            category_pages=profile.get("category_pages"))
        if added:
            print(f"    질문별 담당 페이지 {len(added)}건 새로 지정(question_pages.json)", flush=True)
        html = [f for f in contents if f.lower().endswith((".html", ".htm"))]
        suggestions = [{k: r.get(k) for k in ("category", "question", "page", "new_page_suggestion", "reason")}
                       for r in rows if r.get("keyword") in ("", kw) and r.get("fit") == "poor"]
        return lookup(rows, kw, question, html), suggestions

    def _own_pages(self, profile: dict, files: list[str], contents: dict[str, str]) -> list[dict]:
        """플래너·에디터에게 보여 줄 우리 쪽 자료 — 고칠 파일만. HTML 은 구조로, 텍스트 파일은 원문 그대로."""
        html = [f for f in files if f.lower().endswith((".html", ".htm"))]
        out = own_page_structures(self.repo, {**profile, "focus_pages": html, "editable_pages": []},
                                  max_files=max(len(html), 1)) if html else []
        out += [{"file": f, "text": (contents.get(f) or "")[:12000], "text_truncated": len(contents.get(f) or "") > 12000}
                for f in files if f not in html]
        return out

    def weekly_cycle(self, audit_findings: list[dict] | None = None) -> dict:
        """4단계 선형 주간 사이클: Step 0 선정·경쟁 페이지 → Planner → [Web Searcher] → Editor → Verifier → 배포."""
        profile, facts, rules = self._cfg("site_profile.json"), self._cfg("brand_facts.json"), self._cfg("edit_rules.json")
        summary, competitors = self.summary_provider() if self.summary_provider else ([], [])
        window = self.window_provider() if self.window_provider else None
        question_stats = self.question_provider() if self.question_provider else []  # 질문별 성적(선택)
        previous = previous_cycle_result(self.trace_dir, summary)  # 지난주 수정의 효과(닫힌 피드백 루프)
        if not summary and not audit_findings:
            return {"status": "no_data", "data_window": window}

        # ---- Step 0 (Python): 이번 주 공략 카테고리 1개 + 가장 약한 질문 1개
        print("[1/6] 성적표에서 이번 주 공략 카테고리 선정 중...", flush=True)
        if previous:
            print(f"    지난 사이클 효과: {previous['summary']}", flush=True)
        target = select_target_segment(summary, question_stats=question_stats or None,
                                       competitor_patterns=competitors,
                                       previous_cycles=previous_cycle_targets(self.trace_dir),
                                       audit_findings=audit_findings, brand=profile["brand"],
                                       queries=self._query_sets())
        if not target:  # 성적표·감사 모두 비었으면 공략 대상을 정할 수 없다
            return {"status": "no_weakness", "scorecard": summary, "data_window": window}
        print(f"    이번 주 공략: {target['keyword']} / {target['category']} — {target['rationale']}", flush=True)
        if target.get("target_question"):
            print(f"    공략 질문: {target['target_question']}", flush=True)

        # ---- Step 0 (Python): 공략 질문의 **담당 페이지** — 질문 에이전트가 짝지어 둔 표에서 찾는다
        contents = {f: self.repo.read(f) or "" for f in editable_files(profile)}
        page_entry, new_pages = self._question_page(profile, target, contents)
        target_page = (page_entry or {}).get("page") or category_page(profile, target) or next(
            iter(rank_editable_pages(profile, contents, target, limit=1)), "")
        if page_entry and page_entry.get("intent") in ("most_cited", "most_recommended"):
            if page_entry["intent"] != target.get("intent"):
                print(f"    질문 유형: {target.get('intent')} → {page_entry['intent']}(질문별 지정)", flush=True)
            target.update(intent=page_entry["intent"], intent_basis="질문별 지정", intent_source="question")
        print(f"    담당 페이지: {target_page or '없음'}"
              + (f" — {page_entry.get('reason')}" if page_entry and page_entry.get("reason") else ""), flush=True)
        if page_entry and page_entry.get("fit") == "poor":
            print(f"    ⚠ 이 질문과 잘 맞는 페이지가 없음 — 새 페이지 제안: "
                  f"{page_entry.get('new_page_suggestion') or '(제안 없음)'} (만들지는 사람이 정함)", flush=True)
        # 수정 범위: 사이트 자체가 안 잡히면 메인·llms.txt·sitemap.xml 전체 검토, 아니면 담당 페이지 1개
        site_files = [f for f in SITE_LEVEL_FILES if (contents.get(f) or "").strip()]
        scope, scope_basis = site_scope(summary, target["keyword"], site_scope_tried(self.trace_dir, target["keyword"]),
                                        MIN_EFFECT_SAMPLE)
        if scope == "site" and (not site_files or target.get("kind") == "fact" or not target.get("target_question")):
            scope, scope_basis = "page", "사이트 전체 검토 대상 파일이 없거나 사실 표기 수정이라 담당 페이지를 고침"
        print(f"    수정 범위: {'사이트 전체(' + ', '.join(site_files) + ')' if scope == 'site' else '담당 페이지 1개'}"
              f" — {scope_basis}", flush=True)

        # ---- Step 0 (Python): 그 카테고리의 1등 경쟁 페이지 1건만 끝까지 읽는다
        print("[2/6] 이번 주 공략 질문의 1등 경쟁 페이지 1건 읽는 중..." if target.get("target_question")
              else "[2/6] 이번 주 공략 카테고리의 1등 경쟁 페이지 1건 읽는 중...", flush=True)
        own_domains = list(profile.get("brand_domains") or []) or [profile.get("homepage_url") or ""]
        page, page_note = self._target_competitor_page(competitors, summary, own_domains, target)
        if page:
            print(f"    경쟁 페이지 1건 분석({page.get('selection_reason')}·{page.get('page_kind') or 'clinic'}): "
                  f"{page.get('url')}", flush=True)
            if page.get("selection_scope") == "question":
                print(f"    공략 질문에서 1등인 페이지: {page.get('question')}", flush=True)
            elif target.get("target_question"):
                print("    공략 질문에 쌓인 경쟁 페이지가 없어 카테고리 1등 페이지로 대체", flush=True)
        else:
            print(f"    경쟁 페이지 없음: {page_note}", flush=True)

        # ---- Step 1: Planner (질문 분석·격차 — 파일은 고르지 않는다)
        print("[3/6] 플래너 — 질문 분석·격차 작성 중...", flush=True)
        # 플래너가 보는 우리 쪽 자료는 **고칠 파일뿐**이다: 평소엔 담당 페이지 1개, 사이트 전체 검토일 때는
        # 메인·llms.txt·sitemap.xml 과 "어느 페이지가 어디에 올라 있는지" 사실표(Python 이 센다).
        candidates = site_files if scope == "site" else ([target_page] if target_page else [])
        own_pages = self._own_pages(profile, candidates, contents)
        # 플래너·에디터가 같은 공략 대상을 본다 — 지표 한 벌 + Python 이 정한 `cause_type`
        planner_input = planner_target(target, previous_cycle=previous, audit_findings=audit_findings)
        planner_input.update(target_page=target_page, edit_scope=scope, edit_scope_basis=scope_basis)
        if scope == "site":
            planner_input["site_inventory"] = site_inventory(contents)
        cause_prior = str(planner_input["cause_type"])  # 수치만으로 정한 잠정값(플래너에는 참고로 넘긴다)
        planned: PlannerResult = self.planner.run(
            target=planner_input, competitor_page=page, own_pages=own_pages or None,
            previous_cycle=previous, brand_facts=facts, audit_findings=audit_findings)
        # 최종 원인 유형: 플래너가 낸 격차의 유형 분포로 Python 이 정한다(LLM 출력이 아니다). 격차에 유형 표시가
        # 없으면 잠정값 그대로다. 에디터·기록에는 이 최종값이 간다.
        cause, cause_basis = resolve_cause_type(planner_input, planned.gaps, previous, audit_findings)
        if scope == "site":  # 사이트 전체 검토는 색인·구조 작업이다(본문에 새 주장을 쓰는 주가 아니다)
            cause, cause_basis = "geo_index", f"사이트 전체 검토 — {scope_basis}"
        planner_input = {**planner_input, "cause_type": cause}
        print(f"    원인 유형(Python): {cause} · 격차 {len(planned.gaps)}건 — {cause_basis}", flush=True)

        # ---- Step 2: Web Searcher (content_gap 일 때만) — 추가 검색이 필요한지는 웹 서처가 스스로 정한다
        # 이미 받아 둔 `reference`(논문·기사) 페이지는 웹 서처에 그대로 넘겨 중복 검색 없이 근거로 쓴다.
        ref_page = reference_page_for_searcher(page)
        reference = ({"url": page.get("url"), "title": page.get("title"), "domain": page.get("domain"),
                      "used": bool(ref_page),
                      "reason": "" if ref_page else "이미 받은 본문이 300자 미만이거나 차단(reCAPTCHA) 화면이라 직접 근거로 쓰지 않음"}
                     if page and page.get("page_kind") == "reference" else None)
        evidences: list[dict] = []
        web: WebSearchOutcome | None = None
        # 웹 서처를 돌릴지는 '새 사실이 필요한 격차가 있는가'로 정한다(원인 유형이 아니라). 격차에 유형 표시가
        # 하나도 없을 때만 예전 기준(content_gap 일 때만)으로 돌아간다.
        need_facts = gaps_needing_facts(planned.gaps)
        tags = gap_tag_counts(planned.gaps)
        tagged = bool(tags["structure"] or tags["content"] or tags["unfixable"])
        content_mode = (bool(need_facts) if tagged else cause == "content_gap") and scope != "site"
        if scope == "site":
            skip_reason = "사이트 전체 검토(메인·llms.txt·sitemap.xml)라 외부 근거가 필요 없음"
        elif tagged and not need_facts:
            skip_reason = "새 사실이 필요한 격차가 없음(모두 이미 가진 팩트·페이지 내용으로 메울 수 있음)"
        else:
            skip_reason = "geo_index(구조·색인) 수정만이라 외부 근거가 필요 없음"
        if content_mode:
            print("[4/6] 웹 서처 — 가진 근거로 충분한지 판단 중...", flush=True)
            if need_facts:
                print(f"    새 사실이 필요한 격차 {len(need_facts)}건", flush=True)
            if ref_page:
                print(f"    이미 받은 참고 페이지(논문·기사) 본문을 함께 넘김: {ref_page['url']}", flush=True)
            web = self.web_searcher.run(
                planned, cause_type=cause, needed=True, target=target, brand=profile["brand"], brand_facts=facts,
                cited_pages=[{k: page.get(k) for k in ("domain", "url", "title", "selection_reason", "snippet")}]
                if page else None, competitor_page=ref_page)
            evidences = web.evidences
            verdict = "추가 웹 검색 수행" if web.search_needed else "추가 웹 검색 불필요(가진 근거로 충분)"
            print(f"    판단: {verdict} · 근거 {len(evidences)}건 — {web.reason}", flush=True)
        elif tagged:  # 격차를 모두 가진 팩트로 메울 수 있다 — 검색하지 않는다(시간·구독 사용량 절약)
            print("[4/6] 웹 서처 — 새 사실이 필요한 격차 없음 → 웹 검색 생략", flush=True)
        else:  # geo_index 구조·색인 수정만 — 논문·기사 검색이 필요 없다(시간·구독 사용량 절약)
            print("[4/6] 웹 서처 — geo_index(구조·태그) 수정 → 웹 검색 생략", flush=True)
        web_search = {"ran": content_mode, "search_needed": bool(web.search_needed) if web else False,
                      "reason": (web.reason if web else skip_reason),
                      "skip_reason": "" if content_mode else skip_reason,
                      "gaps_needing_facts": len(need_facts),
                      "evidence_count": len(evidences)}
        effective_facts = {**facts, "facts": facts.get("facts", []) + evidences}
        files = {f: contents.get(f, "") for f in candidates}

        # ---- Step 3(Editor: 파일 1개 선택) → Step 4(Verifier): 반려되면 에디터가 고쳐 다시 낸다
        print(f"[5/6] 에디터 — {', '.join(candidates) or '수정할 파일 없음'} 패치 생성·검수 중", flush=True)
        design_kit = build_design_kit(self.repo, files)
        design_note = kit_problem(design_kit, files)
        if design_note:  # 조용히 건너뛰지 않는다 — 디자인이 날것으로 나갈 수 있으니 사람이 알아야 한다
            print(f"    ⚠ 디자인 검사 제한: {design_note}", flush=True)
        rev = run_revision_loop(diagnosis=planned, cause_type=cause, files=files, brand_facts=effective_facts,
                                edit_rules=rules, site_profile=profile, editor=self.editor,
                                verifier=self.verifier, max_rejections=self.max_rejections,
                                strict_omission_check=self.strict_omission_check,
                                competitor_page=page, target=planner_input, previous_cycle=previous,
                                editable_pages=candidates, own_pages=own_pages,
                                design_kit=design_kit, multi_file=scope == "site")
        print(f"    검수 완료: {rev.decision} (반려 {rev.rejections}회) · 수정 파일: {rev.target_file or '없음'}",
              flush=True)
        applied = applied_technique_ids((rev.patches.model_dump() if rev.patches else {}).get("patches"))
        if applied:
            print(f"    적용한 GEO 기법: {', '.join(applied)}", flush=True)
        result = {"status": "rejected", "data_samples": sum(x.get("n", 0) for x in summary), "data_window": window,
                  "scorecard": summary, "target": target, "previous_cycle": previous,
                  "competitor_page": _trace_page(page), "competitor_note": page_note,
                  "planner": planner_state(planner_input, planned), "target_file": rev.target_file,
                  "cause_type_prior": cause_prior, "cause_type_basis": cause_basis,
                  "editable_candidates": candidates, "target_page": target_page, "page_mapping": page_entry,
                  "edit_scope": scope, "edit_scope_basis": scope_basis, "new_page_suggestions": new_pages,
                  "target_files": sorted({norm_path(p.file) for p in (rev.patches.patches if rev.patches else [])}),
                  "evidence": evidences, "web_search": web_search, "web_search_skipped": not content_mode,
                  "reference_page": reference,
                  "applied_techniques": applied,
                  "design_check": {"stylesheets": design_kit.get("stylesheets") or [],
                                   "classes": len(design_kit.get("classes") or []),
                                   "paragraph_limit": design_kit.get("paragraph_limit"), "problem": design_note},
                  "llm_models": models_used(self.planner.llm),
                  "decision": rev.decision, "rejections": rev.rejections, "attempts": rev.attempts, "publish": None}

        # ---- Step 5 (Python Publisher): 검수 통과분만 배포. 실패 시 사람에게 에스컬레이션(배포 없음).
        if rev.decision == "PASS":
            print("[6/6] 배포 중...", flush=True)
            pub = self.publisher.publish(rev.patched_files, f"geo: {target.get('goal') or planned.question_analysis or ''}"[:160])
            status = "dry_run" if pub.mode == "dry_run" else ("published" if pub.ok else "publish_failed")
            result.update(status=status, publish=pub.to_dict())
        elif not rev.target_file or not (rev.patches and rev.patches.patches):
            print("[6/6] 배포하지 않음 — 에디터가 수정할 파일을 고르지 못함", flush=True)
            result.update(status="no_plan", editor_note="에디터가 수정 가능한 후보 파일(editable_pages)에서 파일을 고르지 못했습니다.")
        else:
            print("[6/6] 배포하지 않음 — 검수 반려(사람 확인 필요)", flush=True)
        return self._finish(result, profile["brand"])

    def _finish(self, result: dict, brand: str) -> dict:
        """실행 기록(cycle_*.json)과 주간 보고서(reports/weekly/<사이트>/*.md)를 남긴다."""
        if not self.trace_dir:
            return result
        self.trace_dir.mkdir(parents=True, exist_ok=True)
        name = trace_name()
        (self.trace_dir / name).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        report_path = _write_weekly_report(self.trace_dir, name, result, brand)
        result["report_path"] = str(report_path)
        return result
