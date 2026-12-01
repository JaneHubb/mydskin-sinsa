"""하루 1회: Raw+Parsed를 Google Drive에 업로드하고 대시보드를 빌드해 전용 Pages 레포에 푸시.

Drive(폴더 ID·서비스 계정)와 대시보드 레포는 선택 사항이다. 비어 있으면 해당 단계만 건너뛰고
reports/dashboard/index.html 은 항상 로컬에 만든다.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime
from pathlib import Path

from dashboard.build_dashboard import build_dashboard

from .gpt_runner import KST


class DriveUploader:
    def __init__(self, credentials_file: str | None = None):
        self.credentials_file = credentials_file or os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"]
        self._svc = None

    def _service(self):
        if self._svc is None:
            from google.oauth2 import service_account  # 지연 import
            from googleapiclient.discovery import build

            creds = service_account.Credentials.from_service_account_file(
                self.credentials_file, scopes=["https://www.googleapis.com/auth/drive.file"])
            self._svc = build("drive", "v3", credentials=creds, cache_discovery=False)
        return self._svc

    def upload(self, path: Path, folder_id: str, name: str | None = None) -> str:
        from googleapiclient.http import MediaFileUpload

        meta = {"name": name or path.name, "parents": [folder_id]}
        f = self._service().files().create(body=meta, media_body=MediaFileUpload(str(path)), fields="id",
                                           supportsAllDrives=True).execute()
        return f["id"]


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


# ---------------------------------------------------------------- 월간 질문 탐색(discover)
# agents/pipeline.py 가 남기는 `reports/discover/` 문서와 `queries.meta.json` 을 읽어 대시보드용 요약으로 만든다.
# 메타가 비어 있거나(예전 run) 없어도 남아 있는 리포트 문서에서 읽어 채운다.
DISCOVER_SECTION = re.compile(r"^<!-- discover: (?P<site>.*?) \| (?P<keyword>.*?) -->$", re.M)
_REP_HEAD = re.compile(r"^# 질문 탐색 리포트 — (?P<brand>.+?) \((?P<keyword>[^()]+)\) · (?P<month>\d{4}-\d{2})\s*$", re.M)
_REP_RESULT = re.compile(r"^- \*\*결과\*\*: 메인 질문 (?P<total>\d+)개 \(유지 (?P<kept>\d+) · 추가 (?P<added>\d+) · 제거 (?P<removed>\d+)\)", re.M)
_REP_SOURCES = re.compile(r"^- \*\*확인한 출처\*\*: (?P<count>\d+)곳(?: · 웹 검색 (?P<searches>\d+)회)?", re.M)
_REP_CHANGE = re.compile(r"^- \*\*\[(?P<category>[^\]]+)\]\*\* (?P<question>.+?) — (?P<reason>.+)$")
_REP_SOURCE = re.compile(r"^- (?:\*\*(?P<name>[^*]+)\*\* )?(?P<url>https?://\S+) — (?P<summary>.*)$", re.M)
_REP_TOPIC = re.compile(r"^- (?P<topic>.+?) \((?P<category>[^)]*)\) — (?P<rest>.+)$", re.M)


def _block(text: str, n: int) -> str:
    """리포트의 `## n.` 섹션 본문(다음 `## ` 앞까지)."""
    m = re.search(rf"^## {n}\.", text, re.M)
    if not m:
        return ""
    nxt = re.search(r"^## ", text[m.end():], re.M)
    return text[m.end():m.end() + nxt.start()] if nxt else text[m.end():]


def parse_discover_report(text: str) -> dict:
    """사람이 읽는 discover 리포트(Markdown) 한 편을 대시보드용 dict 로 읽는다(형식이 깨져도 가능한 만큼만)."""
    out: dict = {"brand": "", "keyword": "", "month": "", "result": {}, "source_count": 0, "search_count": 0,
                 "checked_sources": [], "changes": [], "observed_topics": []}
    if (h := _REP_HEAD.search(text)):
        out.update(h.groupdict())
    if (r := _REP_RESULT.search(text)):
        out["result"] = {k: int(v) for k, v in r.groupdict().items()}
    if (s := _REP_SOURCES.search(text)):
        out["source_count"], out["search_count"] = int(s["count"]), int(s["searches"] or 0)

    action = None
    labels = {"추가": "add", "제거": "remove", "유지": "keep"}
    for raw in _block(text, 2).splitlines():
        line = raw.strip()
        if line.startswith("### "):
            action = labels.get(line[4:].strip())
            continue
        if action and (m := _REP_CHANGE.match(line)):
            out["changes"].append({"action": action, **m.groupdict()})

    for m in _REP_TOPIC.finditer(_block(text, 3)):
        parts = [p.strip() for p in m["rest"].split(" · ")]
        seen = [s for s, label in (("web_trend", "웹 트렌드"), ("suggested_followups", "GPT 후속 질문")) if label in parts]
        out["observed_topics"].append({
            "topic": m["topic"], "category": m["category"] or "", "seen_in": seen,
            "momentum": next((p for p in parts if p in ("surging", "steady", "fading")), "steady"),
            "months": next((int(x) for p in parts for x in re.findall(r"누적 (\d+)개월", p)), 1)})

    for m in _REP_SOURCE.finditer(_block(text, 4)):
        out["checked_sources"].append({"site_name": m["name"] or "", "url": m["url"], "summary": m["summary"].strip()})
    out["source_count"] = out["source_count"] or len(out["checked_sources"])
    return out


def _discover_reports(report_dir: Path, site_id: str) -> dict[str, dict]:
    """reports/discover/ 에서 이 사이트의 키워드별 최신 리포트 문서를 고른다(사이트별 파일 우선, 공용 문서도 읽음)."""
    found: dict[str, dict] = {}
    if not report_dir.is_dir():
        return found
    files = list(report_dir.glob("discover_*.md"))
    if site_id:
        files += list(report_dir.glob(f"{site_id}_discover_*.md"))

    def day(p: Path) -> str:
        m = re.search(r"(\d{8})$", p.stem)
        return m.group(1) if m else ""

    for path in sorted(set(files), key=day, reverse=True):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        marks = list(DISCOVER_SECTION.finditer(text))
        bodies = ([(m["site"], text[m.end():marks[i + 1].start() if i + 1 < len(marks) else len(text)]) for i, m in enumerate(marks)]
                  if marks else [("", text)])  # 표시가 없는 예전 문서는 사이트 구분 없이 한 편
        for site, body in bodies:
            if site not in ("", site_id):
                continue
            parsed = parse_discover_report(body)
            kw = parsed.get("keyword") or ""
            if not kw or kw in found:
                continue  # 날짜 내림차순 → 먼저 만난 것이 최신
            d = day(path)
            found[kw] = {"date": f"{d[:4]}-{d[4:6]}-{d[6:]}" if len(d) == 8 else "", "report_file": path.name,
                         "report_text": body.strip("\n")[:12000], **parsed}
    return found


def discover_context(config_dir: Path, reports_dir: str | Path = "reports", site_id: str | None = None) -> dict:
    """대시보드에 보여 줄 월간 질문 탐색 요약: 사이트의 키워드별 최신 생성일·웹 검색·확인 출처·변경·관찰 주제.

    원본은 `config/sites/<사이트>/queries.meta.json` 이고, 비어 있으면 `reports/discover/` 의 리포트 문서에서 보충한다.
    """
    cfg = Path(config_dir)
    profile = _read_json(cfg / "site_profile.json", {})
    meta = _read_json(cfg / "queries.meta.json", {})
    queries = _read_json(cfg / "queries.json", [])
    history = _read_json(cfg / "queries.history.json", {})
    site = site_id if site_id is not None else (cfg.name if cfg.parent.name == "sites" else "")
    brand = profile.get("brand") or next((q.get("brand") for q in queries if q.get("brand")), "")
    keywords = [str(q["keyword"]) for q in queries if isinstance(q, dict) and q.get("keyword")] or [str(k) for k in meta]
    reports = _discover_reports(Path(reports_dir) / "discover", site)
    items = []
    for kw in keywords:
        m = meta.get(kw) or next((v for k, v in meta.items() if str(k).casefold() == kw.casefold()), {})
        rep = reports.get(kw) or next((v for k, v in reports.items() if k.casefold() == kw.casefold()), {})
        h = (history.get(kw) or next((v for k, v in history.items() if str(k).casefold() == kw.casefold()), {})).get("runs") or []
        run = h[-1] if h else {}  # 마지막 실행 요약: 메타가 오래됐어도 이번 달 추가·제거 건수는 남는다
        if not m and not rep and not run:
            continue  # 아직 질문 탐색을 돌리지 않은 키워드
        sources = [s for s in (m.get("checked_sources") or rep.get("checked_sources") or []) if s.get("url")]
        changes = m.get("changes") or rep.get("changes") or []
        observed = m.get("observed_topics") or rep.get("observed_topics") or []
        res = rep.get("result") or {}
        total = res.get("total") or run.get("questions")
        if total is None:
            total = sum(len(c.get("queries") or []) for q in queries if str(q.get("keyword")) == kw
                        for c in q.get("categories") or [])
        counts = {a: res.get(a) if a in res else (run.get(a) if a in run else sum(1 for c in changes if c.get("action") == a))
                  for a in ("kept", "added", "removed")}
        month = (rep.get("month") or run.get("month") or str(m.get("generated_at") or "")[:7])[:7]
        generated = rep.get("date") or (m.get("generated_at") if str(m.get("generated_at") or "")[:7] == month else "") or ""
        source_count = len(sources) or int(run.get("checked_sources") or rep.get("source_count") or 0)
        items.append({
            "keyword": kw,
            "month": month,
            "generated_at": generated,
            "search_count": int(m.get("web_search_requests") or rep.get("search_count") or 0),
            "search_queries": list(m.get("web_search_queries") or [])[:6],
            "source_count": source_count,
            "counts": {"total": total, **counts},
            "checked_sources": [{k: s.get(k) or "" for k in ("site_name", "url", "summary")} for s in sources],
            "changes": [{k: c.get(k) or "" for k in ("action", "category", "question", "reason")} for c in changes],
            "observed_topics": observed,
            "sources_note": (f"이번 달 출처 {source_count}곳은 기록됐지만 원문 목록(리포트 파일)이 남아 있지 않습니다."
                             if source_count > len(sources) else ""),
            "changes_note": ("이번 달 변경 건수는 기록됐지만 상세 내역(질문·사유)이 남아 있지 않습니다."
                             if not changes and any(counts.values()) else ""),
            "report_file": rep.get("report_file", ""),
            "report_text": rep.get("report_text", ""),
        })
    return {"site": site, "brand": brand, "keywords": items}


def onboarding_context(config_dir: Path, data_dir: Path) -> dict:
    """대시보드에 함께 보여 줄 온보딩 점검·팩트·최근 주간 사이클 요약(모두 로컬 파일)."""
    findings = _read_json(config_dir / "audit.json", {}).get("findings", [])
    facts = _read_json(config_dir / "brand_facts.json", {}).get("facts", [])
    traces = sorted((data_dir / "traces").glob("cycle_*.json"))
    cycles = []
    # 실제 반영(published)된 것만 주차(YYYY-Www)별 최신 1건씩 남긴다
    by_week: dict[str, dict] = {}
    for tr in traces:
        t = _read_json(tr, {})
        if t.get("status") != "published":
            continue
        last = (t.get("attempts") or [{}])[-1]
        dt = datetime.strptime(tr.stem[6:], "%Y%m%d_%H%M%S")
        wk = dt.strftime("%Y-W%W")
        # 4단계 이후 기록은 planner 자체가 분석(cause_type·question_analysis·gaps)이고, 이전 기록은 planner.plan·plan 에 목표가 있다
        # (2필드 플래너 이후 목표 문장은 Step 0 이 만든 target.goal 에 있다 — 대시보드 주차별 목표로 그대로 쓴다)
        planner = t.get("planner") or {}
        targets = ((planner.get("plan") or t.get("plan") or {}).get("priority_targets")
                   or ([{"goal": planner["goal"]}] if planner.get("goal") else [])
                   or ([{"goal": (t.get("target") or {})["goal"]}] if (t.get("target") or {}).get("goal") else []))
        patches = last.get("patches", {}).get("patches", [])
        stamp = tr.stem[6:]
        parts = tr.parts
        md_text = ""
        if len(parts) >= 3 and parts[-2] == "traces" and parts[-4] == "data":
            md_file = Path(*parts[:-4]) / "reports" / "weekly" / parts[-3] / f"{stamp}.md"
            if md_file.exists():
                md_text = md_file.read_text(encoding="utf-8")
        if not md_text:
            rows = (t.get("scorecard") or (t.get("diagnosis") or {}).get("weaknesses") or [])
            ws = "\n".join(
                f"- {w.get('keyword')} · {w.get('category')}: 테스트 {int(w.get('n') or 0)}회, "
                f"인용 {w.get('citation_rate',0)*100:.1f}%, 추천 {w.get('recommendation_rate',0)*100:.1f}%"
                for w in rows
            )
            ps = "\n".join(f"- {p.get('file')}: {p.get('rationale') or ''}" for p in patches)
            md_text = f"# 주간 GEO 보고서 ({dt.strftime('%Y-%m-%d %H:%M')})\n\n## 1. 현재 성적표\n{ws}\n\n## 2. 에디터 수정 요약\n{ps}\n\n## 3. 검수 (Verifier)\n- {t.get('decision')} (반려 {t.get('rejections', 0)}회)"
        by_week[wk] = {
            "at": dt.strftime("%Y-%m-%d %H:%M"),
            "day": dt.strftime("%Y-%m-%d"),
            "week": wk,
            "status": t.get("status"), "decision": t.get("decision"), "rejections": t.get("rejections", 0),
            "files": sorted({p["file"] for p in patches}),
            "summary": (patches[0].get("rationale") or "") if patches else "",
            "report_md": md_text,
            "violations": len(last.get("gate", {}).get("violations", [])),
            "targets": [x.get("goal", "") for x in targets],
        }
    cycles = sorted(by_week.values(), key=lambda c: c["at"], reverse=True)
    cycle = cycles[0] if cycles else None
    queries = _read_json(config_dir / "queries.json", [])
    order = {"high": 0, "medium": 1, "low": 2}
    return {
        "findings": sorted(({k: f[k] for k in ("severity", "check", "file", "detail")} for f in findings
                            if f["check"] != "fact_conflict" and not (f.get("file") in ("robots.txt", "sitemap.xml") and "/sinsa/" in f.get("detail", ""))),
                           key=lambda f: order.get(f["severity"], 3)),
        "facts": {"total": len(facts), "canonical": sum(bool(f.get("canonical")) for f in facts),
                  "needs_review": sum(bool(f.get("conflict")) for f in facts)},
        "cycle": cycle,
        "cycles": cycles,
        "queries": queries if isinstance(queries, list) else [],
    }


def merge_contexts(parts: list[tuple[str, dict]]) -> dict:
    """사이트별 점검 요약을 한 화면용으로 합친다(파일명 앞에 사이트 id)."""
    multi = len(parts) > 1
    findings, facts, cycles, latest_by_site, queries, discover = [], {"total": 0, "canonical": 0, "needs_review": 0}, [], [], [], []
    for site, c in parts:
        findings += [{**f, "file": f"{site}:{f['file']}" if multi else f["file"]} for f in c.get("findings", [])]
        for k in facts:
            facts[k] += c.get("facts", {}).get(k, 0)
        site_cycles = c.get("cycles") or ([c["cycle"]] if c.get("cycle") else [])
        for cy in site_cycles:
            cycles.append({**cy, "site": site, "files": [f"{site}:{x}" if multi else x for x in cy["files"]]})
        if site_cycles:
            latest_by_site.append({**site_cycles[0], "site": site, "files": [f"{site}:{x}" if multi else x for x in site_cycles[0]["files"]]})
        queries += c.get("queries", [])
        if c.get("discover") and c["discover"].get("keywords"):
            discover.append({**c["discover"], "site": c["discover"].get("site") or site})
    cycles.sort(key=lambda c: c["at"], reverse=True)
    order = {"high": 0, "medium": 1, "low": 2}
    return {"findings": sorted(findings, key=lambda f: order.get(f["severity"], 3)), "facts": facts,
            "cycle": cycles[0] if cycles else None, "cycles": cycles[:30], "latest_by_site": latest_by_site,
            "queries": queries, "discover": discover}


def run_daily(*, config_dir: str | Path | None = None, data_dir: str | Path | None = None,
              sites: list[tuple[str, str | Path, str | Path]] | None = None, reports_dir: str | Path = "reports",
              drive=None, dashboard_repo=None, upload: bool = True, sample: bool = False, day: str | None = None,
              brand: str | None = None, drive_folder_id: str | None = None, dashboard_name: str = "index.html") -> dict:
    """brand·drive_folder_id를 주면 site_profile.json 없이도 동작(온보딩 전 사이트).
    sites=[(site_id, config_dir, data_dir), ...]를 주면 사이트별로 Drive 업로드하고 대시보드는 한 장으로 합친다."""
    if sites is None:
        sites = [("", config_dir, data_dir)]
    sites = [(sid, Path(c), Path(d)) for sid, c, d in sites]
    config_dir, data_dir, reports_dir = sites[0][1], sites[0][2], Path(reports_dir)
    profile = _read_json(config_dir / "site_profile.json", {})
    profile["brand"] = brand or profile.get("brand", "")
    if drive_folder_id is not None:
        profile["drive_folder_id"] = drive_folder_id
    day = day or datetime.now(KST).strftime("%Y-%m-%d")
    result: dict = {"day": day, "uploaded": [], "drive": "skipped", "dashboard_push": "skipped"}

    # 1) Drive 업로드(선택). 매니페스트로 중복 방지.
    folder = profile.get("drive_folder_id") or os.getenv("DRIVE_FOLDER_ID", "")
    if not upload:
        result["drive"] = "skipped: 로컬 대시보드 빌드만 실행"
    elif not folder:
        result["drive"] = "skipped: drive_folder_id 비어 있음"
    elif drive is None and not os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON"):
        result["drive"] = "skipped: GOOGLE_SERVICE_ACCOUNT_JSON 비어 있음"
    else:
        drive = drive or DriveUploader()
        for sid, _, d_dir in sites:
            manifest_path = d_dir / "drive_manifest.json"
            manifest = _read_json(manifest_path, {})
            files = sorted((d_dir / "raw" / day).glob("*.json")) + [p for p in [d_dir / "parsed" / f"{day}.jsonl"] if p.exists()]
            for p in files:
                key = f"{p.relative_to(d_dir).as_posix()}:{p.stat().st_size}"
                if key not in manifest:
                    kind = "raw" if p.suffix == ".json" else "parsed"
                    prefix = f"{sid}_" if sid else ""
                    manifest[key] = drive.upload(p, folder, f"{prefix}{kind}_{p.name}")
                    result["uploaded"].append(p.name)
            if files:
                manifest_path.parent.mkdir(parents=True, exist_ok=True)
                manifest_path.write_text(json.dumps(manifest, indent=1))
        result["drive"] = f"ok: {len(result['uploaded'])}개 업로드"

    # 2) 대시보드 빌드(항상) → 전용 GitHub Pages 레포 커밋/푸시(선택)
    out = reports_dir / "dashboard" / dashboard_name
    parts = []
    for sid, c, d in sites:
        part = onboarding_context(c, d)
        part["discover"] = discover_context(c, reports_dir, site_id=sid or None)
        parts.append((sid, part))
    ctx = merge_contexts(parts)
    html = build_dashboard([d / "geo.db" for _, _, d in sites], out, brand=profile["brand"], context=ctx, sample=sample)
    result["dashboard"] = str(out)
    if dashboard_repo is not None:
        commit = dashboard_repo.commit_and_merge({dashboard_name: html}, f"dashboard: {day}")
        if commit:
            dashboard_repo.push()
        result["dashboard_push"] = f"ok: {commit}" if commit else "ok: 변경 없음"
    elif upload:
        result["dashboard_push"] = "skipped: dashboard_repo 비어 있음"
    return result
