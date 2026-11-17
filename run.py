"""실운영 CLI: 에이전트(agents/)와 인프라(collector/, deploy/, dashboard/)를 여기서만 조립한다."""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

from agents import GeoPipeline, get_llm
from agents.onboarding import Onboarding, OnboardingInput
from collector import storage
from collector.gpt_runner import KST, GptRunner, collect_once, preflight
from deploy.git_repo import GitRepo
from deploy.http import HttpClient
from deploy.publisher import DryRunPublisher, Publisher, uploader_from_env

ROOT = Path(__file__).parent
REPORTS = ROOT / "reports"


def _load_env(path: Path = ROOT / ".env") -> None:
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.split(" #", 1)[0].strip()
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                if v.strip():
                    os.environ.setdefault(k.strip(), v.strip())


def _target(tid: str) -> dict:
    return json.loads((ROOT / "config" / "targets.json").read_text(encoding="utf-8"))[tid]


def _repo(name: str, required: bool) -> GitRepo:
    if not name:
        sys.exit("소스 레포(owner/name)가 비어 있습니다. config/targets.json 의 repo 를 채우세요.")
    repo = GitRepo(ROOT / "workdir" / name.replace("/", "__"), f"https://github.com/{name}.git", token=os.getenv("GITHUB_TOKEN"))
    repo.sync(required=required)
    return repo


def _publisher(profile: dict, repo: GitRepo, dry_run: bool, target: str):
    if dry_run:
        return DryRunPublisher(profile, repo, REPORTS / "dry_run" / target)
    cafe24 = profile["deploy"]["mode"] == "cafe24_sftp"
    return Publisher(profile, repo, uploader_from_env() if cafe24 else None, HttpClient())


def _abs(p: str) -> str:
    return str(p if Path(p).is_absolute() else ROOT / p)


def _runner(data: Path) -> GptRunner:
    selectors = json.loads((ROOT / "config" / "selectors.json").read_text(encoding="utf-8"))
    return GptRunner(selectors, data / "raw",
                     user_data_dir=_abs(os.getenv("CHATGPT_USER_DATA_DIR") or "data/chrome_profile"),
                     storage_state=_abs(os.getenv("CHATGPT_STORAGE_STATE") or "data/chatgpt_state.json"),
                     headless=os.getenv("CHATGPT_HEADLESS", "0") == "1", debug_dir=data / "debug")


def main() -> None:
    _load_env()
    ap = argparse.ArgumentParser(description="리주비놀 GEO 자동화")
    ap.add_argument("command", choices=["onboard", "discover", "collect", "weekly", "daily", "dashboard"])
    ap.add_argument("--target", default="re2omyd")
    ap.add_argument("--dry-run", action="store_true", help="weekly: 커밋/푸시/업로드 없이 reports/dry_run/ 에 패치만 생성")
    ap.add_argument("--no-deploy", action="store_true", help="onboard: 설정·점검 파일만 생성(커밋/푸시/업로드 없음)")
    ap.add_argument("--strict-omission-check", action="store_true", help="논문 실험용: 단점 누락도 반려")
    ap.add_argument("--force", action="store_true", help="onboard: config 3종을 LLM으로 재생성(fact_id가 바뀜)")
    ap.add_argument("--preflight", action="store_true", help="collect: 질문 없이 로그인·임시채팅·셀렉터만 점검")
    ap.add_argument("--sample", action="store_true", help="dashboard: 수집 데이터가 없으면 '샘플' 표시와 함께 예시 데이터로 렌더링")
    a = ap.parse_args()
    t = _target(a.target)
    cfg, data = ROOT / t["config_dir"], ROOT / "data" / a.target

    if a.command == "onboard":
        repo = _repo(t["repo"], required=not a.no_deploy)
        ob = Onboarding(get_llm(), repo, HttpClient(), cfg)
        fields = OnboardingInput.__dataclass_fields__
        state = ob.run(OnboardingInput(**{k: v for k, v in t.items() if k in fields}), force=a.force)
        res = None if a.no_deploy else ob.deploy_initial_fixes(_publisher(state["site_profile"], repo, False, a.target), state)
        print(json.dumps({"findings": state["findings"], "publish": res.to_dict() if res else None}, ensure_ascii=False, indent=2))
        return

    profile = json.loads((cfg / "site_profile.json").read_text(encoding="utf-8"))
    if a.command == "collect":  # 2시간마다. LLM 미사용.
        runner = _runner(data)
        if a.preflight:
            print(json.dumps(preflight(runner), ensure_ascii=False, indent=2))
            return
        rows = collect_once(config_dir=cfg, data_dir=data, runner=runner)
        print(f"수집 {len(rows)}턴: {rows[0]['keyword']} / {rows[0]['category']} "
              f"(인용 {sum(r['cited'] for r in rows)}, 추천 {sum(r['recommended'] for r in rows)}, 언급 {sum(r['mentioned'] for r in rows)})")
    elif a.command in ("daily", "dashboard"):  # LLM 미사용. Drive·대시보드 레포는 설정돼 있을 때만.
        from collector.daily_sync import run_daily

        dash = profile.get("dashboard_repo") or os.getenv("DASHBOARD_REPO", "")

        out = run_daily(config_dir=cfg, data_dir=data, reports_dir=REPORTS, sample=a.sample,
                        upload=a.command == "daily",
                        dashboard_repo=(_repo(dash, required=True) if a.command == "daily" and dash else None))
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        repo = _repo(profile["source_repo"], required=not (a.dry_run or a.command == "discover"))

        def summary():
            conn = storage.connect(data / "geo.db")
            try:
                return storage.summarize(conn, (datetime.now(KST) - timedelta(days=7)).strftime("%Y-%m-%d"))
            finally:
                conn.close()

        pipe = GeoPipeline(llm=get_llm(), config_dir=cfg, repo=repo, publisher=_publisher(profile, repo, a.dry_run, a.target),
                           summary_provider=summary, trace_dir=data / "traces",
                           strict_omission_check=a.strict_omission_check)
        if a.command == "discover":
            print(f"질문 세트 {len(pipe.discover_queries())}개 → {cfg / 'queries.json'}")
        else:
            audit = json.loads((cfg / "audit.json").read_text(encoding="utf-8"))["findings"] if (cfg / "audit.json").exists() else None
            r = pipe.weekly_cycle(audit)
            print(json.dumps({k: r.get(k) for k in ("status", "decision", "rejections", "data_samples", "publish")},
                             ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
