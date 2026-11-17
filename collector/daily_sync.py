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
    cycle = None
    if traces:
        t = _read_json(traces[-1], {})
        last = (t.get("attempts") or [{}])[-1]
        cycle = {
            "at": datetime.strptime(traces[-1].stem[6:], "%Y%m%d_%H%M%S").strftime("%Y-%m-%d %H:%M"),
            "status": t.get("status"), "decision": t.get("decision"), "rejections": t.get("rejections"),
            "files": sorted({p["file"] for p in last.get("patches", {}).get("patches", [])}),
            "violations": len(last.get("gate", {}).get("violations", [])),
            "targets": [x["goal"] for x in t.get("plan", {}).get("priority_targets", [])],
        }
    order = {"high": 0, "medium": 1, "low": 2}
    return {
        "findings": sorted(({k: f[k] for k in ("severity", "check", "file", "detail")} for f in findings
                            if f["check"] != "fact_conflict"), key=lambda f: order.get(f["severity"], 3)),
        "facts": {"total": len(facts), "canonical": sum(bool(f.get("canonical")) for f in facts),
                  "needs_review": sum(bool(f.get("conflict")) for f in facts)},
        "cycle": cycle,
    }


def run_daily(*, config_dir: str | Path, data_dir: str | Path, reports_dir: str | Path = "reports",
              drive=None, dashboard_repo=None, upload: bool = True, sample: bool = False, day: str | None = None) -> dict:
    config_dir, data_dir, reports_dir = Path(config_dir), Path(data_dir), Path(reports_dir)
    profile = json.loads((config_dir / "site_profile.json").read_text(encoding="utf-8"))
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
        manifest_path = data_dir / "drive_manifest.json"
        manifest = _read_json(manifest_path, {})
        files = sorted((data_dir / "raw" / day).glob("*.json")) + [p for p in [data_dir / "parsed" / f"{day}.jsonl"] if p.exists()]
        for p in files:
            key = f"{p.relative_to(data_dir).as_posix()}:{p.stat().st_size}"
            if key not in manifest:
                kind = "raw" if p.suffix == ".json" else "parsed"
                manifest[key] = drive.upload(p, folder, f"{kind}_{p.name}")
                result["uploaded"].append(p.name)
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(json.dumps(manifest, indent=1))
        result["drive"] = f"ok: {len(result['uploaded'])}개 업로드"

    # 2) 대시보드 빌드(항상) → 전용 GitHub Pages 레포 커밋/푸시(선택)
    out = reports_dir / "dashboard" / "index.html"
    html = build_dashboard(data_dir / "geo.db", out, brand=profile["brand"],
                           context=onboarding_context(config_dir, data_dir), sample=sample)
    result["dashboard"] = str(out)
    if dashboard_repo is not None:
        commit = dashboard_repo.commit_and_merge({"index.html": html}, f"dashboard: {day}")
        if commit:
            dashboard_repo.push()
        result["dashboard_push"] = f"ok: {commit}" if commit else "ok: 변경 없음"
    elif upload:
        result["dashboard_push"] = "skipped: dashboard_repo 비어 있음"
    return result
