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
from collector.targets import Targets
from deploy.git_repo import GitRepo, SftpMirrorRepo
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


def _targets() -> Targets:
    return Targets.load(ROOT / "config" / "targets.json")


def _dirs(site: dict) -> tuple[Path, Path]:
    cfg, data = ROOT / site["config_dir"], ROOT / "data" / site["site_id"]
    _stop_if_folders_not_renamed(site, cfg, data)
    return cfg, data


def _stop_if_folders_not_renamed(site: dict, cfg: Path, data: Path) -> None:
    """사이트 이름을 바꿨는데(`former_ids`) 예전 이름의 폴더에 아직 파일이 남아 있으면 실행을 멈추고 옮기는 방법을 알려 준다.

    그냥 진행하면 새 이름으로 빈 폴더가 만들어져, 그동안 쌓은 수집 기록·설정을 못 읽고 처음부터 다시 쌓게 된다.
    `git pull` 이 새 이름의 폴더(`config/sites/skin-botox`, `reports/weekly/skin-botox`)를 미리 만들어 두면
    예전 폴더에 파일이 그대로 있어도 '새 폴더가 없을 때'라는 조건에 걸리지 않으므로,
    '새 폴더가 있는지'가 아니라 '예전 폴더에 내용이 남아 있는지'를 기준으로 막는다.
    """
    moves, merges = [], []
    for old in site.get("former_ids") or []:
        targets = ((data, ROOT / "data" / old, "data"),
                   (cfg, cfg.parent / old, "config"),
                   (REPORTS / "weekly" / site["site_id"], REPORTS / "weekly" / old, "reports"))
        for new_dir, old_dir, kind in targets:
            if not old_dir.is_dir() or not any(old_dir.iterdir()):
                continue                                # 빈 폴더는 읽을 내용이 없으니 막지 않는다
            old_rel, new_rel = old_dir.relative_to(ROOT), new_dir.relative_to(ROOT)
            if not new_dir.exists():
                moves.append(f"mv {old_rel} {new_rel}")
            elif kind == "data":
                merges.append(f"{old_rel} 와 {new_rel} 가 모두 있습니다. 둘 다 지우지 말고 먼저 확인하세요 — "
                              f"geo.db 가 양쪽에 있을 수 있으니 크기·수정 시각을 비교해 기록이 많은 쪽을 남기고 "
                              f"나머지는 백업한 뒤 정리하세요.")
            else:
                merges.append(f"mv -n {old_rel}/* {new_rel}/ && rmdir {old_rel}"
                              f"   # 같은 이름의 파일은 mv -n 이 건너뜁니다. rmdir 이 실패하면 남은 파일(숨김 파일 포함)을 직접 비교하세요")
    if moves or merges:
        lines = []
        if moves:
            lines.append("프로젝트 폴더에서 아래 명령을 먼저 실행하세요:\n  " + "\n  ".join(moves))
        if merges:
            lines.append("아래 폴더는 새 이름의 폴더가 이미 있어 그대로 옮길 수 없습니다(예전 폴더를 새 폴더 안에 넣지 마세요):\n  "
                         + "\n  ".join(merges))
        raise SystemExit(f"사이트 이름이 '{site['site_id']}'(으)로 바뀌었는데 예전 이름의 폴더에 파일이 남아 있습니다.\n"
                         + "\n".join(lines))


def _brand(site: dict) -> dict:
    return {k: site[k] for k in ("brand", "brand_aliases", "alias_all_of", "brand_domains")}


def _need_repo(T: Targets, site_id: str, command: str) -> None:
    if not T.repo_connected(site_id):
        sys.exit(f"'{site_id}'는 소스 레포가 연결되지 않아 {command} 를 실행할 수 없습니다. "
                 f"config/targets.json sites.{site_id}.repo 를 채우세요(discover·collect·dashboard는 가능).")


def _repo(name: str, required: bool, site: dict | None = None) -> GitRepo:
    if not name:
        if site and site.get("deploy_mode") == "cafe24_sftp":
            repo = SftpMirrorRepo(ROOT / "workdir" / f"cafe24__{site['site_id']}", site["remote_path"], uploader_from_env)
            repo.sync(required=required)
            return repo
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


def _runner(data: Path, raw_dir: Path | None = None) -> GptRunner:
    selectors = json.loads((ROOT / "config" / "selectors.json").read_text(encoding="utf-8"))
    return GptRunner(selectors, raw_dir or data / "raw",
                     user_data_dir=_abs(os.getenv("CHATGPT_USER_DATA_DIR") or "data/chrome_profile"),
                     storage_state=_abs(os.getenv("CHATGPT_STORAGE_STATE") or "data/chatgpt_state.json"),
                     headless=os.getenv("CHATGPT_HEADLESS", "0") == "1", debug_dir=data / "debug")


def _experiment(a, T: Targets) -> None:
    from collector.experiment import MODES, CodexRunner, pick_questions, run_experiment

    modes = [m.strip() for m in a.modes.split(",") if m.strip()]
    if bad := [m for m in modes if m not in MODES]:
        sys.exit(f"--modes 는 {MODES} 중에서: {bad}")
    plan, brand, data_of = [], None, {}
    for kw in [k.strip() for k in a.keywords.split(",") if k.strip()]:
        k = T.keyword(kw)
        site = T.site(k["site"])
        cfg, data = _dirs(site)
        brand = brand or _brand(site)
        qsets = json.loads((cfg / "queries.json").read_text(encoding="utf-8"))
        qs = pick_questions(qsets, k["keyword"], a.max_queries)
        for q in qs:
            data_of[q["qid"]] = data
        plan += qs
    now = datetime.now(KST)
    out = Path(a.out) if a.out else ROOT / "data" / "experiment" / f"{now:%Y%m%dT%H%M}"
    codex = None
    if "codex" in modes:
        codex = CodexRunner(a.codex_bin, a.codex_model)
        print(f"codex: {codex.check()}")
    n = len(plan) * a.reps * len(modes)
    print(f"질문 {len(plan)}개 × 반복 {a.reps} × 방식 {modes} = {n}건 → {out}")
    first_data = next(iter(data_of.values()))  # 브라우저 프로필·디버그 덤프 위치(사이트 무관, 같은 로그인)
    summary = run_experiment(plan=plan, out_dir=out, modes=modes, brand=brand, codex=codex, reps=a.reps,
                             browser_factory=lambda raw_dir: _runner(first_data, raw_dir))
    for o in summary["overall"]:
        rate = lambda x: "-" if x is None else f"{x * 100:.0f}%"  # noqa: E731
        print(f"[{o['keyword']}·{o['mode']}] n={o['n']} 실패={o['errors']} 언급 {rate(o['mention_rate'])} "
              f"추천 {rate(o['recommend_rate'])} 인용 {rate(o['cite_rate'])} 평균순위 {o['avg_rank'] or '-'}")
    print(f"출처 도메인 겹침(Jaccard): {summary['domain_overlap']['jaccard']} · 실패 {summary['n_errors']}건")
    print(f"리포트: {out / 'summary.md'}")


def main() -> None:
    _load_env()
    ap = argparse.ArgumentParser(description="마이디피부과 신사점 GEO 자동화")
    ap.add_argument("command", choices=["onboard", "discover", "collect", "weekly", "daily", "dashboard", "experiment"])
    ap.add_argument("--target", help="사이트 id(config/targets.json sites). onboard·weekly 기본 re2omyd")
    ap.add_argument("--keyword", help="discover·collect 대상 키워드. collect 생략 시 KST 짝수/홀수 시각으로 자동 선택")
    ap.add_argument("--dry-run", action="store_true", help="weekly: 커밋/푸시/업로드 없이 reports/dry_run/ 에 패치만 생성")
    ap.add_argument("--no-deploy", action="store_true", help="onboard: 설정·점검 파일만 생성(커밋/푸시/업로드 없음)")
    ap.add_argument("--strict-omission-check", action=argparse.BooleanOptionalAction, default=True,
                    help="weekly: 부작용·주의·개인차 같은 주의 문구가 줄거나 팩트의 단점이 빠지면 반려(기본 켜짐). "
                         "끄려면 --no-strict-omission-check")
    ap.add_argument("--force", action="store_true", help="onboard: config 3종을 LLM으로 재생성(fact_id가 바뀜)")
    ap.add_argument("--preflight", action="store_true", help="collect: 질문 없이 로그인·임시채팅·셀렉터만 점검")
    ap.add_argument("--sample", action="store_true", help="dashboard: 수집 데이터가 없으면 '샘플' 표시와 함께 예시 데이터로 렌더링")
    ex = ap.add_argument_group("experiment(브라우저 vs codex 비교)")
    ex.add_argument("--keywords", default="re2o,스킨보톡스", help="experiment: 쉼표 구분 키워드")
    ex.add_argument("--modes", default="browser,codex", help="experiment: browser,codex 중 선택(쉼표)")
    ex.add_argument("--max-queries", type=int, help="experiment: 키워드당 메인 질문 수 상한(카테고리 번갈아 선택)")
    ex.add_argument("--reps", type=int, default=1, help="experiment: 질문당 반복 횟수(모드별)")
    ex.add_argument("--codex-bin", default=os.getenv("CODEX_BIN", "codex"), help="experiment: codex 실행 파일")
    ex.add_argument("--codex-model", default=os.getenv("CODEX_MODEL") or None, help="experiment: codex -m 모델(생략=기본)")
    ex.add_argument("--out", help="experiment: 결과 폴더(기본 data/experiment/<시각>)")
    a = ap.parse_args()
    T = _targets()

    if a.command == "experiment":  # 하루짜리 비교 실험. 운영 geo.db 에는 쓰지 않는다.
        _experiment(a, T)
        return

    if a.command == "discover":  # 키워드별 → 해당 사이트 config_dir/queries.json. 소스 레포 불필요.
        kws = [T.keyword(a.keyword)] if a.keyword else [k for k in T.keywords if not a.target or k["site"] == a.target]
        now = datetime.now(KST)
        for k in kws:
            site = T.site(k["site"])
            cfg, data = _dirs(site)
            llm = get_llm()
            pipe = GeoPipeline(llm=llm, config_dir=cfg, repo=None, publisher=None, reports_dir=REPORTS)
            pipe.discover_queries([k["keyword"]], brand=site["brand"], site_summary=k.get("discover_context"),
                                  data_dir=data, now=now)
            res = pipe.last_discover.get(k["keyword"], {})
            ch = res.get("changes", [])
            meta = getattr(llm, "last_meta", {}) or {}
            searches = f", 웹 검색 {meta['web_search_requests']}회" if "web_search_requests" in meta else ""
            print(f"[{k['keyword']} → {k['site']}] 메인 질문 {res.get('questions', 0)}개 "
                  f"(유지 {sum(c['action'] == 'keep' for c in ch)} · 추가 {sum(c['action'] == 'add' for c in ch)} · "
                  f"제거 {sum(c['action'] == 'remove' for c in ch)}) · 확인한 출처 {len(res.get('checked_sources', []))}곳"
                  f"{searches} → {cfg / 'queries.json'}")
            if res.get("report"):
                print(f"    리포트: {res['report']}")
            if pipe.last_queries_backup:
                print(f"    이전 목록 백업: {pipe.last_queries_backup}")
        return

    if a.command == "collect":  # 매시. LLM 미사용. --keyword 생략 시 등록된 모든 키워드 순차 수집.
        now = datetime.now(KST)
        kws = [T.keyword(a.keyword)] if a.keyword else list(T.keywords)
        if a.preflight:
            print(json.dumps(preflight(_runner(_dirs(T.site(kws[0]["site"]))[1])), ensure_ascii=False, indent=2))
            return
        for k in kws:
            site = T.site(k["site"])
            cfg, data = _dirs(site)
            rows = collect_once(config_dir=cfg, data_dir=data, runner=_runner(data), now=now, keyword=k["keyword"], brand=_brand(site))
            print(f"[{now:%H}시 {k['keyword']} → {k['site']}] 수집 {len(rows)}턴: {rows[0]['category']} "
                  f"(인용 {sum(r['cited'] for r in rows)}, 추천 {sum(r['recommended'] for r in rows)}, 언급 {sum(r['mentioned'] for r in rows)})")
        return

    if a.command in ("daily", "dashboard"):  # LLM 미사용. 브랜드 1장. Drive·대시보드 레포는 설정돼 있을 때만.
        from collector.daily_sync import run_daily

        ids = [a.target] if a.target else list(T.sites)
        sites = [(sid, *_dirs(T.site(sid))) for sid in ids]
        dash = T.brand.get("dashboard_repo") or os.getenv("DASHBOARD_REPO", "")
        out = run_daily(sites=sites, reports_dir=REPORTS, sample=a.sample, upload=a.command == "daily",
                        brand=T.brand["name"], drive_folder_id=T.brand.get("drive_folder_id", ""),
                        dashboard_repo=_repo(dash, required=True) if a.command == "daily" and dash else None)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return

    if a.command == "onboard":
        site_id = a.target or "re2omyd"
        site = T.site(site_id)
        cfg, data = _dirs(site)
        _need_repo(T, site_id, a.command)
        repo = _repo(site["repo"], required=not a.no_deploy, site=site)
        ob = Onboarding(get_llm(), repo, HttpClient(), cfg)
        fields = OnboardingInput.__dataclass_fields__
        state = ob.run(OnboardingInput(**{k: v for k, v in site.items() if k in fields}), force=a.force)
        res = None if a.no_deploy else ob.deploy_initial_fixes(_publisher(state["site_profile"], repo, False, site_id), state)
        print(json.dumps({"findings": state["findings"], "publish": res.to_dict() if res else None}, ensure_ascii=False, indent=2))
        return

    ids = list(T.sites) if a.target == "all" else [a.target or "re2omyd"]
    for site_id in ids:
        site = T.site(site_id)
        cfg, data = _dirs(site)
        _need_repo(T, site_id, a.command)
        profile = json.loads((cfg / "site_profile.json").read_text(encoding="utf-8"))
        repo = _repo(profile["source_repo"], required=not a.dry_run, site=site)

        now = datetime.now(KST)
        since = storage.weekly_since(data / "traces", now)  # 최근 7일, 직전 주간 실행이 더 오래됐으면 그 이후 전부

        def _with_db(fn):
            conn = storage.connect(data / "geo.db")  # 수집 전이면 빈 DB → 테스트 0회로 진행
            try:
                return fn(conn)
            finally:
                conn.close()

        def summary():
            return _with_db(lambda c: storage.summarize(c, since, brand_domains=profile.get("brand_domains")))

        def window():
            return _with_db(lambda c: storage.window_info(c, since, now.isoformat()))

        def questions():
            return _with_db(lambda c: storage.question_stats(c, since))  # 질문별 성적(공략 질문 정조준)

        pipe = GeoPipeline(llm=get_llm(), config_dir=cfg, repo=repo, publisher=_publisher(profile, repo, a.dry_run, site_id),
                           summary_provider=summary, window_provider=window, question_provider=questions,
                           trace_dir=data / "traces", strict_omission_check=a.strict_omission_check)
        audit = json.loads((cfg / "audit.json").read_text(encoding="utf-8"))["findings"] if (cfg / "audit.json").exists() else None
        r = pipe.weekly_cycle(audit)
        print(f"=== {site_id} ===")
        print(json.dumps({k: r.get(k) for k in ("status", "decision", "rejections", "data_samples", "data_window",
                                                "target", "competitor_page", "publish")},
                         ensure_ascii=False, indent=2))


if __name__ == "__main__":
    from collector.gpt_runner import CollectorError
    from collector.targets import TargetError

    try:
        main()
    except (CollectorError, TargetError) as e:  # 운영 오류는 한 줄로(cron 로그 가독성). 그 외 버그는 traceback 유지.
        sys.exit(f"[{type(e).__name__}] {e}")
