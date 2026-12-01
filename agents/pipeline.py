"""주간 개선 사이클: 진단 → 플랜 → (전략 diff → 독립 검수) 최대 2회 반려 루프 → 배포.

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

from .diagnosis import DiagnosisAgent, fetch_competitor_pages, own_page_structures
from .evidence import EvidenceResearchAgent
from .orchestrator import OrchestratorAgent
from .prechecks import norm_path
from .query_discovery import QueryDiscoveryAgent
from .query_tracking import (HISTORY_FILE, history_payload, load_history, month_str, reconcile, render_report,
                             save_history, update_history)
from .schemas import Category, Diagnosis, GateDecision, PatchSet, Plan, Query, QuerySet, Violation, Weakness
from .strategy import StrategyAgent

KST = timezone(timedelta(hours=9))


@dataclass
class RevisionResult:
    decision: str
    rejections: int
    patches: PatchSet | None
    patched_files: dict[str, str]
    attempts: list[dict] = field(default_factory=list)  # 실험 로그용 전체 트레이스


def _scope_violations(plan: Plan, patches: PatchSet) -> list[Violation]:
    allowed = {norm_path(t.file): set(t.allowed_fact_ids) for t in plan.priority_targets}
    out = []
    for p in patches.patches:
        f = norm_path(p.file)
        if f not in allowed:
            out.append(Violation(file=p.file, claim=p.file, reason="플랜에 없는 파일 수정"))
            continue
        extra = set(p.cited_fact_ids) - allowed[f]
        if extra:
            out.append(Violation(file=f, claim=", ".join(sorted(extra)), reason="플랜의 allowed_fact_ids 밖 팩트 인용"))
    if not patches.patches:
        out.append(Violation(file="*", claim="", reason="패치가 비어 있음"))
    return out


def run_revision_loop(*, plan: Plan, files: dict[str, str], brand_facts: dict, edit_rules: dict, site_profile: dict,
                      strategy: StrategyAgent, orchestrator: OrchestratorAgent, max_rejections: int = 2,
                      strict_omission_check: bool = False) -> RevisionResult:
    violations: list[Violation] | None = None
    attempts: list[dict] = []
    patches: PatchSet | None = None
    for attempt in range(max_rejections + 1):
        patches = strategy.run(plan, files, brand_facts, edit_rules, violations)
        scope = _scope_violations(plan, patches)
        if scope:
            decision, patched = GateDecision(decision="FAIL", violations=scope), {}
        else:
            decision, patched = orchestrator.review(files, patches, brand_facts, site_profile, edit_rules,
                                                    strict_omission_check)
        attempts.append({"attempt": attempt + 1, "patches": patches.model_dump(), "gate": decision.model_dump()})
        if decision.decision == "PASS":
            return RevisionResult("PASS", attempt, patches, patched, attempts)
        violations = decision.violations
    return RevisionResult("FAIL", max_rejections, patches, {}, attempts)


KST = timezone(timedelta(hours=9))


def trace_name(now: datetime | None = None) -> str:
    """주간 실행 기록 파일명. 서버 시간대와 무관하게 KST(collector.storage.weekly_since 가 KST로 읽는다)."""
    return (now or datetime.now(KST)).astimezone(KST).strftime("cycle_%Y%m%d_%H%M%S.json")


def _write_weekly_report(trace_dir: Path, name: str, result: dict, brand: str) -> Path:
    """주간 진단·플래닝·수정·검수 결과를 비전문가도 10초 만에 읽을 수 있는 보고서로 아카이빙한다."""
    parts = trace_dir.parts
    if len(parts) >= 3 and parts[-1] == "traces" and parts[-3] == "data":
        out_dir = Path(*parts[:-3]) / "reports" / "weekly" / parts[-2]
    else:
        out_dir = trace_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = name.removeprefix("cycle_").removesuffix(".json")
    st_map = {"published": "실제 반영 완료", "dry_run": "미리보기(미반영)", "rejected": "검수 반려(미반영)", "publish_failed": "반영 실패"}
    weaknesses = result.get("diagnosis", {}).get("weaknesses", [])
    targets = result.get("plan", {}).get("priority_targets", [])
    last = (result.get("attempts") or [{}])[-1]
    patches = last.get("patches", {}).get("patches", [])
    violations = last.get("gate", {}).get("violations", [])

    lines = [
        f"# 주간 GEO 보고서 — {brand} ({stamp[:4]}-{stamp[4:6]}-{stamp[6:8]} {stamp[9:11]}:{stamp[11:13]})",
        "",
        f"- **진행 결과**: {st_map.get(result.get('status'), result.get('status'))} (검수 {result.get('decision')}, 반려 {result.get('rejections', 0)}회)",
        f"- **분석 표본**: 최근 ChatGPT 대화 {result.get('data_samples', 0)}세션",
        "",
        "## 1. 카테고리별 현재 성적표",
        "",
        "| 키워드 · 카테고리 | 인용률 | 추천률 | 진단 원인 |",
        "| --- | ---: | ---: | --- |",
    ]
    cause_map = {"geo_index": "검색·인용 노출 부족", "content_gap": "추천 근거 내용 부족"}
    for w in weaknesses:
        lines.append(
            f"| {w.get('keyword')} · {w.get('category')} | "
            f"{w.get('citation_rate', 0)*100:.1f}% | {w.get('recommendation_rate', 0)*100:.1f}% | "
            f"{cause_map.get(w.get('cause_type'), w.get('cause_type'))} |"
        )

    lines += ["", "## 2. 이번 주 수정 대상 & 변경 요약"]
    if not targets:
        lines.append("- 수정 대상 없음")
    for t in targets:
        mode = "구조·태그 보강" if t.get("strategy_type") == "html" else "의료 정보·소식 보강"
        lines.append(f"- **페이지**: `{t.get('file')}` ({mode})")
    for p in patches:
        rat = (p.get("rationale") or p.get("reason") or "패치 생성").strip()
        lines.append(f"- **변경 내용 (`{p.get('file')}`)**: {rat}")

    if violations:
        lines += ["", f"## 3. 검수에서 남은 확인 사항 ({len(violations)}건)"]
        for v in violations:
            lines.append(f"- `{v.get('file', '')}`: {v.get('reason') or v.get('detail', v)}")

    if result.get("publish"):
        pub = result["publish"]
        if pub.get("commit"):
            lines += ["", f"## 4. 배포 기록", f"- 커밋 `{pub.get('commit')}` · 배포 성공 `{pub.get('ok')}`"]
    comp = result.get("competitor_pages") or []
    if comp:
        reason_map = {"most_recommended": "추천형 구간 · 추천된 병원 페이지",
                      "most_cited": "인용형 구간 · 가장 많이 인용된 페이지",
                      "most_cited_fallback_for_recommendation": "추천형 구간 · 추천 병원 페이지 미수집 대체"}
        lines += ["", "## 부록. 이번 주 분석한 경쟁 페이지(전체 구조 기준)"]
        for p in comp:
            st = p.get("stats") or {}
            lines.append(f"- **{p.get('segment')}** · {p.get('title') or p.get('url')} — "
                         f"{reason_map.get(p.get('selection_reason'), p.get('selection_reason'))}"
                         f" (소제목 {st.get('headings', 0)} · 표 {st.get('tables', 0)} · "
                         f"FAQ {st.get('faq_questions', 0)} · 본문 {st.get('text_length', 0)}자)")
            lines.append(f"  - {p.get('url')}")
    md_path = out_dir / f"{stamp}.md"
    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return md_path


def fact_weaknesses(findings: list[dict], brand: str) -> list[Weakness]:
    """감사의 site_fact_mismatch를 진단 항목으로 바꾼다(LLM 미사용). 노출 지표가 아니라 사실 정합성 문제라
    비율은 측정값이 아님(표본 0)을 summary에 명시한다."""
    groups: dict[str, list[dict]] = {}
    for f in findings:
        if f["check"] == "site_fact_mismatch":
            groups.setdefault(f["detail"].split(" ", 1)[0].rstrip(":"), []).append(f)
    return [Weakness(keyword=brand, category=f"사실 정합성({key})", citation_rate=0.0, recommendation_rate=0.0,
                     mention_rate=0.0, cause_type="content_gap",
                     competitor_gap_summary="노출 지표 표본 없음(n=0, 수치 무의미). 온보딩 감사 결과: "
                     + " / ".join(f"{x['file']}: {x['detail']}" for x in items)[:900])
            for key, items in groups.items()]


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


class GeoPipeline:
    def __init__(self, *, llm, config_dir: str | Path, repo, publisher,
                 summary_provider: Callable[[], tuple[list[dict], list[dict]]] | None = None,
                 window_provider: Callable[[], dict] | None = None,
                 trace_dir: str | Path | None = None, strict_omission_check: bool = False, max_rejections: int = 2,
                 reports_dir: str | Path | None = None):
        self.config_dir = Path(config_dir)
        self.repo, self.publisher, self.summary_provider = repo, publisher, summary_provider
        self.window_provider = window_provider  # 분석 구간 표본 현황(수집 공백 포함) 기록용
        self.trace_dir = Path(trace_dir) if trace_dir else None
        self.reports_dir = Path(reports_dir) if reports_dir else None  # 기본: 프로젝트 루트의 reports/
        self.strict_omission_check, self.max_rejections = strict_omission_check, max_rejections
        self.last_queries_backup: Path | None = None  # discover 직전 목록 백업 위치(로그·검토용)
        self.last_discover: dict[str, dict] = {}  # discover 키워드별 결과 요약(로그·테스트용)
        self.query_agent = QueryDiscoveryAgent(llm)
        self.diagnosis_agent = DiagnosisAgent(llm)
        self.evidence_agent = EvidenceResearchAgent(llm)
        self.orchestrator = OrchestratorAgent(llm)
        self.strategy = StrategyAgent(llm)

    def _cfg(self, name: str) -> dict:
        return json.loads((self.config_dir / name).read_text(encoding="utf-8"))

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
        return sets

    def _write_discover_report(self, keyword: str, now: datetime, body: str) -> tuple[Path, Path | None]:
        """날짜별 discover 문서에 이 사이트·키워드 섹션을 합쳐 쓴다.

        같은 날 `sinsa` 가 `re2omyd` 리포트를 덮어쓰지 않도록, 공용 `discover_YYYYMMDD.md` 안에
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

    def weekly_cycle(self, audit_findings: list[dict] | None = None) -> dict:
        profile, facts, rules = self._cfg("site_profile.json"), self._cfg("brand_facts.json"), self._cfg("edit_rules.json")
        summary, competitors = self.summary_provider() if self.summary_provider else ([], [])
        window = self.window_provider() if self.window_provider else None
        print("[1/5] 진단·경쟁사 비교 중...", flush=True)
        own_domains = list(profile.get("brand_domains") or []) or [profile.get("homepage_url") or ""]
        comp_pages = fetch_competitor_pages(competitors, exclude_domains=own_domains,
                                            segments=summary) if summary else []
        own_pages = own_page_structures(self.repo, profile) if summary else []
        if comp_pages:
            print(f"    경쟁 페이지 {len(comp_pages)}건 전체 분석: "
                  + ", ".join(f"{p.get('segment', '')}({p.get('selection_reason')}) {p.get('url')}"
                              for p in comp_pages), flush=True)
        queries_by_seg: dict[str, list[str]] = {}
        if summary and (self.config_dir / "queries.json").exists():
            for qs in self._cfg("queries.json"):
                kw = qs.get("keyword", "")
                for cat in qs.get("categories", []):
                    queries_by_seg[f"{kw} / {cat.get('name', '')}"] = [q["main"] for q in cat.get("queries", [])]
        weaknesses = self.diagnosis_agent.run(
            summary, competitors, competitor_pages=comp_pages, queries_by_segment=queries_by_seg or None,
            own_pages=own_pages or None,
        ).weaknesses if summary else []
        weaknesses += fact_weaknesses(audit_findings or [], profile["brand"])  # 사실 불일치는 항상 최우선 입력
        diagnosis = Diagnosis(weaknesses=weaknesses)
        if not summary and not weaknesses:
            return {"status": "no_data", "data_window": window}
        if not diagnosis.weaknesses:
            return {"status": "no_weakness", "diagnosis": diagnosis.model_dump()}
        print(f"[2/5] 오케스트레이터 플래닝 중... (약점 {len(diagnosis.weaknesses)}건)", flush=True)
        plan = self.orchestrator.plan(diagnosis, profile, facts, audit_findings)
        if not plan.priority_targets:
            return {"status": "no_plan", "diagnosis": diagnosis.model_dump()}
        print(f"[3/5] 외부 근거 수집 중... (대상 {len(plan.priority_targets)}개)", flush=True)
        evidences = self.evidence_agent.run(plan, weaknesses, profile["brand"],
                                            cited_pages=[{k: p.get(k) for k in
                                                          ("domain", "url", "title", "selection_reason", "snippet")}
                                                         for p in comp_pages] or None)
        effective_facts = {**facts, "facts": facts.get("facts", []) + evidences}
        if evidences:
            ev_ids = [e["fact_id"] for e in evidences]
            for t in plan.priority_targets:
                if t.strategy_type == "content":
                    t.allowed_fact_ids = list(dict.fromkeys(t.allowed_fact_ids + ev_ids))
        files = {t.file: self.repo.read(t.file) or "" for t in plan.priority_targets}
        print(f"[4/5] 전략 패치 생성·게이트키퍼 검수 중... ({', '.join(t.file for t in plan.priority_targets)})", flush=True)
        rev = run_revision_loop(plan=plan, files=files, brand_facts=effective_facts, edit_rules=rules, site_profile=profile,
                                strategy=self.strategy, orchestrator=self.orchestrator,
                                max_rejections=self.max_rejections, strict_omission_check=self.strict_omission_check)
        print(f"[5/5] 검수 완료: {rev.decision} (반려 {rev.rejections}회)", flush=True)
        result = {"status": "rejected", "data_samples": sum(x.get("n", 0) for x in summary), "data_window": window,
                  "diagnosis": diagnosis.model_dump(), "plan": plan.model_dump(),
                  "competitor_pages": [{k: p.get(k) for k in ("segment", "selection_reason", "clinic", "url", "title", "stats")}
                                       for p in comp_pages],
                  "decision": rev.decision, "rejections": rev.rejections, "attempts": rev.attempts, "publish": None}
        if rev.decision == "PASS":  # 검수 통과분만 배포. 실패 시 사람에게 에스컬레이션(배포 없음).
            goals = "; ".join(t.goal for t in plan.priority_targets)[:120]
            pub = self.publisher.publish(rev.patched_files, f"geo: {goals}")
            status = "dry_run" if pub.mode == "dry_run" else ("published" if pub.ok else "publish_failed")
            result.update(status=status, publish=pub.to_dict())
        if self.trace_dir:
            self.trace_dir.mkdir(parents=True, exist_ok=True)
            name = trace_name()
            (self.trace_dir / name).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
            report_path = _write_weekly_report(self.trace_dir, name, result, profile["brand"])
            result["report_path"] = str(report_path)
        return result
