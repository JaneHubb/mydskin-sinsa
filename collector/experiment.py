"""하루짜리 비교 실험: 같은 질문을 브라우저(ChatGPT 임시채팅) vs codex CLI(웹검색)로 물어 브랜드 언급·추천 차이를 본다.

- 질문: 키워드별 queries.json 의 메인 질문(후속 질문 없이 단일 턴 — 두 방식을 같은 조건으로 비교).
  --max-queries 로 키워드당 질문 수를 줄이면 카테고리를 번갈아 골라 소규모로도 카테고리가 고르게 섞인다.
- 판정: 운영 수집과 같은 parser.parse_raw(BrandMatcher·brand_domains). 운영 DB(geo.db)에는 쓰지 않는다.
- 산출물(out_dir): raw/<mode>/*.json, results.jsonl(턴별), results.csv, summary.json, summary.md
"""
from __future__ import annotations

import csv
import json
import logging
import random
import re
import shutil
import subprocess
import tempfile
import time
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

from . import parser
from .gpt_runner import KST, CollectorError, clean_url

log = logging.getLogger("geo.experiment")

MODES = ("browser", "codex")
_MD_LINK = re.compile(r"\[([^\]]*)\]\((https?://[^)\s]+)\)")
_BARE_URL = re.compile(r"(?<![(\[])\bhttps?://[^\s)\]>\"'`]+")


class CodexError(CollectorError):
    pass


def pick_questions(query_sets: list[dict], keyword: str, max_queries: int | None = None) -> list[dict]:
    """키워드의 메인 질문 목록. 카테고리를 번갈아(round-robin) 뽑아 max_queries 개로 자른다."""
    qs = next((q for q in query_sets if q["keyword"].casefold() == keyword.casefold()), None)
    if qs is None:
        raise CollectorError(f"queries.json 에 키워드 '{keyword}' 질문 세트가 없습니다. discover 를 먼저 실행하세요.")
    cats = [(c["name"], [q["main"] for q in c["queries"]]) for c in qs["categories"]]
    out, i = [], 0
    while any(i < len(qs_) for _, qs_ in cats):
        for name, mains in cats:
            if i < len(mains):
                out.append({"keyword": qs["keyword"], "category": name, "main": mains[i],
                            "qid": f"{qs['keyword']}#{len(out) + 1:02d}"})
        i += 1
    return out[:max_queries] if max_queries else out


def extract_urls(text: str) -> list[dict]:
    """답변 본문의 마크다운 링크·맨 URL → sources(section='inline')."""
    seen, out = set(), []
    for title, url in _MD_LINK.findall(text):
        u = clean_url(url.rstrip(".,;"))
        if u not in seen:
            seen.add(u)
            out.append({"url": u, "title": title.strip(), "section": "inline"})
    for url in _BARE_URL.findall(_MD_LINK.sub("", text)):
        u = clean_url(url.rstrip(".,;"))
        if u not in seen:
            seen.add(u)
            out.append({"url": u, "title": "", "section": "inline"})
    return out


class CodexRunner:
    """`codex exec` 비대화 모드 + 라이브 웹검색. ChatGPT 계정 로그인(codex login)을 그대로 쓴다.

    빈 임시 폴더에서 읽기 전용 샌드박스로 실행해 로컬 파일·명령에 영향을 주지 않게 한다."""

    def __init__(self, binary: str = "codex", model: str | None = None, timeout_s: float = 600,
                 extra_args: list[str] | None = None, run=subprocess.run):
        self.binary, self.model, self.timeout_s = binary, model, timeout_s
        self.extra_args, self.run = list(extra_args or []), run

    def resolve(self) -> str:
        path = shutil.which(self.binary) or (self.binary if Path(self.binary).exists() else None)
        if not path:
            raise CodexError(f"codex 실행 파일을 찾지 못했습니다({self.binary}). 설치: "
                             "curl -fsSL https://chatgpt.com/codex/install.sh | sh  → 새 터미널에서 codex login")
        return path

    def check(self) -> str:
        """설치·로그인 확인. 로그인 상태 문자열 반환, 안 돼 있으면 CodexError."""
        p = self.run([self.resolve(), "login", "status"], capture_output=True, text=True, timeout=60)
        out = ((p.stdout or "") + (p.stderr or "")).strip()
        if p.returncode != 0 or re.search(r"not logged in|로그인되어 있지", out, re.I):
            raise CodexError(f"codex 로그인이 필요합니다: `codex login` (ChatGPT로 로그인) · 상태: {out[:200]}")
        return out.splitlines()[0] if out else "logged in"

    def command(self, prompt: str, workdir: Path, last_msg: Path) -> list[str]:
        cmd = [self.resolve(), "exec", "--json", "--skip-git-repo-check", "--sandbox", "read-only",
               "-c", 'web_search="live"', "-C", str(workdir), "-o", str(last_msg)]
        if self.model:
            cmd += ["-m", self.model]
        return cmd + self.extra_args + [prompt]

    def ask(self, question: str) -> dict:
        with tempfile.TemporaryDirectory(prefix="geo-codex-") as tmp:
            tmp = Path(tmp)
            last = tmp / "last_message.md"
            t0 = time.monotonic()
            try:
                p = self.run(self.command(question, tmp, last), capture_output=True, text=True, timeout=self.timeout_s)
            except subprocess.TimeoutExpired as e:
                raise CodexError(f"codex 응답 시간 초과({self.timeout_s:.0f}초)") from e
            elapsed = time.monotonic() - t0
            final = last.read_text(encoding="utf-8").strip() if last.exists() else ""
        events, searches, messages = [], [], []
        for line in (p.stdout or "").splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            events.append(ev)
            item = ev.get("item") or {}
            kind = item.get("type") or item.get("item_type") or ""
            if "web_search" in kind and ev.get("type", "").endswith("completed"):
                searches.append(item.get("query") or (item.get("action") or {}).get("query") or "")
            elif kind in ("agent_message", "assistant_message") and ev.get("type", "").endswith("completed"):
                messages.append(item.get("text", ""))
        if p.returncode != 0 or not (final or messages):
            err = (p.stderr or "").strip().splitlines()[-3:]
            hint = " — `codex login` 이 필요할 수 있습니다" if re.search(r"auth|login|401", " ".join(err), re.I) else ""
            raise CodexError(f"codex exec 실패(code {p.returncode}){hint}: {' / '.join(err)[:300]}")
        text = final or messages[-1]
        return {"question": question, "is_followup": False, "answer_text": text, "answer_html": "",
                "sources": extract_urls(text), "sources_panel_text": "", "sources_panel_html": "",
                "suggested_followups": [], "web_searches": [s for s in searches if s],
                "elapsed_s": round(elapsed, 1), "n_events": len(events)}


def _slug(s: str) -> str:
    return re.sub(r"[^0-9A-Za-z가-힣]+", "-", s).strip("-")


def run_experiment(*, plan: list[dict], out_dir: str | Path, modes: list[str], brand: dict,
                   browser_factory=None, codex: CodexRunner | None = None, reps: int = 1,
                   pause_s: tuple[float, float] = (8, 15), sleep=time.sleep, clock=lambda: datetime.now(KST)) -> dict:
    """plan: [{keyword, category, main, qid}]. 질문마다 rep 회 × 모드를 번갈아(시간대 편향 최소화) 묻는다.
    한 건이 실패해도 error 행을 남기고 계속한다."""
    out_dir = Path(out_dir)
    (out_dir / "raw").mkdir(parents=True, exist_ok=True)
    matcher = parser.BrandMatcher(brand["brand_aliases"], brand.get("alias_all_of"))
    results_path = out_dir / "results.jsonl"
    rows: list[dict] = []
    total, n = len(plan) * reps * len(modes), 0
    for rep in range(1, reps + 1):
        for q in plan:
            order = modes if (rep + len(rows)) % 2 else list(reversed(modes))  # 모드 순서를 번갈아 선후 효과 상쇄
            for mode in order:
                n += 1
                now = clock()
                log.info("[%d/%d] %s rep%d %s: %s", n, total, mode, rep, q["qid"], q["main"])
                base = {"mode": mode, "rep": rep, "qid": q["qid"], "keyword": q["keyword"],
                        "category": q["category"], "question": q["main"], "ts": now.isoformat(timespec="seconds")}
                try:
                    if mode == "browser":
                        runner = browser_factory(out_dir / "raw" / "browser")
                        raw_path = runner.run_unit({"brand": brand["brand"], "keyword": q["keyword"],
                                                    "category": q["category"], "main": q["main"], "followups": []}, now)
                        raw = json.loads(raw_path.read_text(encoding="utf-8"))
                    elif mode == "codex":
                        turn = codex.ask(q["main"])
                        run_id = f"{now:%Y%m%dT%H%M%S}_codex_{_slug(q['qid'])}_r{rep}"
                        raw = {"run_id": run_id, "ts": now.isoformat(timespec="seconds"), "brand": brand["brand"],
                               "keyword": q["keyword"], "category": q["category"], "mode": "codex",
                               "codex_model": codex.model, "turns": [turn]}
                        raw_path = out_dir / "raw" / "codex" / f"{run_id}.json"
                        raw_path.parent.mkdir(parents=True, exist_ok=True)
                        raw_path.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
                    else:
                        raise CollectorError(f"알 수 없는 모드: {mode}")
                    parsed = parser.parse_raw(raw, matcher, brand["brand_domains"], str(raw_path))[0]
                    t = raw["turns"][0]
                    row = {**base, "ok": 1, "error": "", "run_id": raw["run_id"],
                           **{k: parsed[k] for k in ("mentioned", "recommended", "rank", "cited", "brand_match",
                                                     "competitors", "source_domains")},
                           "n_sources": len(t.get("sources", [])), "answer_chars": len(t.get("answer_text", "")),
                           "web_searches": t.get("web_searches", []), "raw_path": str(raw_path)}
                except Exception as e:  # noqa: BLE001  한 건 실패로 하루 실험 전체를 멈추지 않는다
                    log.warning("%s %s 실패: %s", mode, q["qid"], e)
                    row = {**base, "ok": 0, "error": f"{type(e).__name__}: {e}"[:500]}
                rows.append(row)
                with results_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
                if mode == "browser" and n < total:
                    sleep(random.uniform(*pause_s))
    summary = summarize(rows)
    write_reports(out_dir, rows, summary)
    return summary


def _rate(xs: list[dict], key: str) -> float | None:
    return round(sum(x[key] for x in xs) / len(xs), 3) if xs else None


def summarize(rows: list[dict]) -> dict:
    ok = [r for r in rows if r.get("ok")]
    by_mode: dict[tuple, list] = defaultdict(list)
    for r in ok:
        by_mode[(r["keyword"], r["mode"])].append(r)
    overall = []
    for (kw, mode), rs in sorted(by_mode.items()):
        ranks = [r["rank"] for r in rs if r["rank"]]
        doms = Counter(d for r in rs for d in r["source_domains"])
        comps = Counter(c for r in rs for c in r["competitors"])
        overall.append({"keyword": kw, "mode": mode, "n": len(rs),
                        "errors": sum(1 for r in rows if not r.get("ok") and r["keyword"] == kw and r["mode"] == mode),
                        "mention_rate": _rate(rs, "mentioned"), "recommend_rate": _rate(rs, "recommended"),
                        "cite_rate": _rate(rs, "cited"),
                        "avg_rank": round(sum(ranks) / len(ranks), 2) if ranks else None,
                        "avg_sources": round(sum(r["n_sources"] for r in rs) / len(rs), 1),
                        "top_domains": doms.most_common(8), "top_competitors": comps.most_common(8)})
    per_q: dict[str, dict] = {}
    for r in ok:
        d = per_q.setdefault(r["qid"], {"qid": r["qid"], "keyword": r["keyword"], "category": r["category"],
                                         "question": r["question"]})
        m = d.setdefault(r["mode"], {"n": 0, "mentioned": 0, "recommended": 0, "ranks": []})
        m["n"] += 1
        m["mentioned"] += r["mentioned"]
        m["recommended"] += r["recommended"]
        if r["rank"]:
            m["ranks"].append(r["rank"])
    questions = []
    for d in per_q.values():
        b, c = d.get("browser"), d.get("codex")
        d["mention_diff"] = (round(c["mentioned"] / c["n"] - b["mentioned"] / b["n"], 3) if b and c else None)
        questions.append(d)
    dom_sets = {m: {x for r in ok if r["mode"] == m for x in r["source_domains"]} for m in MODES}
    inter, union = dom_sets["browser"] & dom_sets["codex"], dom_sets["browser"] | dom_sets["codex"]
    return {"overall": overall, "questions": sorted(questions, key=lambda d: d["qid"]),
            "domain_overlap": {"jaccard": round(len(inter) / len(union), 3) if union else None,
                               "both": sorted(inter), "browser_only": sorted(dom_sets["browser"] - inter),
                               "codex_only": sorted(dom_sets["codex"] - inter)},
            "n_rows": len(rows), "n_errors": len(rows) - len(ok)}


def _pct(x) -> str:
    return "-" if x is None else f"{x * 100:.0f}%"


def write_reports(out_dir: Path, rows: list[dict], summary: dict) -> None:
    (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    cols = ["ts", "mode", "rep", "qid", "keyword", "category", "question", "ok", "mentioned", "recommended", "rank",
            "cited", "brand_match", "n_sources", "answer_chars", "source_domains", "competitors", "error", "raw_path"]
    with (out_dir / "results.csv").open("w", encoding="utf-8-sig", newline="") as fh:  # 엑셀 한글 깨짐 방지 BOM
        w = csv.DictWriter(fh, cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({**r, **{k: "; ".join(r.get(k, [])) for k in ("source_domains", "competitors")}})
    L = ["# 브라우저 vs codex 비교 실험", "", f"- 전체 {summary['n_rows']}건 (실패 {summary['n_errors']}건)", "",
         "| 키워드 | 방식 | n | 언급률 | 추천률 | 인용률 | 평균 순위 | 평균 출처 수 |", "|---|---|---|---|---|---|---|---|"]
    for o in summary["overall"]:
        L.append(f"| {o['keyword']} | {o['mode']} | {o['n']} | {_pct(o['mention_rate'])} | {_pct(o['recommend_rate'])} | "
                 f"{_pct(o['cite_rate'])} | {o['avg_rank'] or '-'} | {o['avg_sources']} |")
    L += ["", "## 질문별 언급(언급 수/시도 수)", "", "| 질문 | 카테고리 | 브라우저 | codex |", "|---|---|---|---|"]
    for q in summary["questions"]:
        cell = lambda m: f"{q[m]['mentioned']}/{q[m]['n']}" if m in q else "-"  # noqa: E731
        L.append(f"| {q['qid']} {q['question'][:40]} | {q['category']} | {cell('browser')} | {cell('codex')} |")
    ov = summary["domain_overlap"]
    L += ["", f"## 출처 도메인 겹침 (Jaccard {ov['jaccard']})", "",
          f"- 공통: {', '.join(ov['both'][:15]) or '-'}", f"- 브라우저만: {', '.join(ov['browser_only'][:15]) or '-'}",
          f"- codex만: {', '.join(ov['codex_only'][:15]) or '-'}", ""]
    (out_dir / "summary.md").write_text("\n".join(L), encoding="utf-8")
