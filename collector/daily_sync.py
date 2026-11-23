"""하루 1회: Raw+Parsed를 Google Drive에 업로드하고 대시보드를 빌드해 전용 Pages 레포에 푸시.

Drive(폴더 ID·서비스 계정)와 대시보드 레포는 선택 사항이다. 비어 있으면 해당 단계만 건너뛰고
reports/dashboard/index.html 은 항상 로컬에 만든다.
"""
from __future__ import annotations

import json
import os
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
        targets = t.get("plan", {}).get("priority_targets", [])
        patches = last.get("patches", {}).get("patches", [])
        stamp = tr.stem[6:]
        parts = tr.parts
        md_text = ""
        if len(parts) >= 3 and parts[-2] == "traces" and parts[-4] == "data":
            md_file = Path(*parts[:-4]) / "reports" / "weekly" / parts[-3] / f"{stamp}.md"
            if md_file.exists():
                md_text = md_file.read_text(encoding="utf-8")
        if not md_text:
            ws = "\n".join(
                f"- {w.get('keyword')} · {w.get('category')}: 인용 {w.get('citation_rate',0)*100:.1f}%, 추천 {w.get('recommendation_rate',0)*100:.1f}% ({w.get('cause_type')})"
                for w in t.get("diagnosis", {}).get("weaknesses", [])
            )
            ps = "\n".join(f"- {p.get('file')}: {p.get('rationale') or ''}" for p in patches)
            md_text = f"# 주간 GEO 보고서 ({dt.strftime('%Y-%m-%d %H:%M')})\n\n## 1. 진단\n{ws}\n\n## 2. 수정 요약\n{ps}\n\n## 3. 검수\n- {t.get('decision')} (반려 {t.get('rejections', 0)}회)"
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
    findings, facts, cycles, latest_by_site, queries = [], {"total": 0, "canonical": 0, "needs_review": 0}, [], [], []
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
    cycles.sort(key=lambda c: c["at"], reverse=True)
    order = {"high": 0, "medium": 1, "low": 2}
    return {"findings": sorted(findings, key=lambda f: order.get(f["severity"], 3)), "facts": facts,
            "cycle": cycles[0] if cycles else None, "cycles": cycles[:30], "latest_by_site": latest_by_site,
            "queries": queries}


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
    ctx = merge_contexts([(sid, onboarding_context(c, d)) for sid, c, d in sites])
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
