"""질문 → 담당 페이지 짝(질문별 담당 페이지).

질문마다 "이 질문의 답이 있어야 하는 페이지"를 하나씩 정해 둔다. 주간 사이클은 공략 질문이 정해지면 이 표에서
담당 페이지를 찾아 **그 페이지 하나만** 진단·수정한다(Python 이 고른다 — 플래너·에디터는 파일을 고르지 않는다).

- 짝은 질문 에이전트(`QueryDiscoveryAgent.map_pages`)가 **질문을 만든 뒤 별도 호출**로 정한다. 질문을 만들 때는
  우리 사이트 정보를 주지 않는다는 원칙(질문이 우리 병원에 맞춰지지 않게)을 지키기 위해서다.
- 에이전트는 반드시 페이지 하나를 고른다. 많이 어긋나면 `fit="poor"` 와 새 페이지 제안을 남기고, 만들지 말지는
  사람이 주간 보고서를 보고 정한다.
- 저장 위치: `config/sites/<사이트>/question_pages.json`. 사람이 고친 줄은 `"source": "manual"` 로 두면 덮어쓰지 않는다.
"""
from __future__ import annotations

import html as html_lib
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .prechecks import norm_path

FILE = "question_pages.json"
SITE_LEVEL_FILES = ("index.html", "llms.txt", "sitemap.xml")  # 사이트 자체가 안 잡힐 때 전체 검토하는 파일
_KST = timezone(timedelta(hours=9))
_SCRIPT = re.compile(r"<(script|style)\b.*?</\1>", re.S | re.I)
_TAGS = re.compile(r"<[^>]+>")
_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.S | re.I)
_HEAD = re.compile(r"<h([12])\b[^>]*>(.*?)</h\1>", re.S | re.I)
_SKIP = re.compile(r"(^|/)(404|50\d)\.html?$", re.I)


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", html_lib.unescape(_TAGS.sub(" ", text or ""))).strip()


def question_key(question: str) -> str:
    """질문을 찾는 열쇠 — 띄어쓰기·문장부호가 조금 달라져도 같은 질문으로 본다."""
    return re.sub(r"[\s\W_]+", "", str(question or "")).casefold()


def page_catalog(contents: dict[str, str]) -> list[dict]:
    """짝짓기 에이전트에게 보여 줄 우리 페이지 목록: 파일·제목·소제목·첫머리(본문 전체는 주지 않는다)."""
    out = []
    for f, raw in contents.items():
        if not str(f).lower().endswith((".html", ".htm")) or _SKIP.search(str(f)) or not (raw or "").strip():
            continue
        body = _SCRIPT.sub(" ", raw)
        title = _TITLE.search(raw)
        heads = [_clean(h) for _lv, h in _HEAD.findall(body)]
        text = _clean(re.sub(r"<(header|nav|footer)\b.*?</\1>", " ", body, flags=re.S | re.I))
        out.append({"file": norm_path(f), "title": _clean(title.group(1)) if title else "",
                    "headings": [h for h in heads if h][:14], "opening": text[:300], "chars": len(text)})
    return out


def load_map(config_dir: str | Path) -> list[dict]:
    path = Path(config_dir) / FILE
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = raw.get("pages") if isinstance(raw, dict) else raw
    return [r for r in rows or [] if isinstance(r, dict) and r.get("question") and r.get("page")]


def save_map(config_dir: str | Path, rows: list[dict]) -> None:
    path = Path(config_dir) / FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = {"_note": "질문별 담당 페이지. 질문 에이전트가 정한다(source=agent). 사람이 고친 줄은 source 를 manual 로 "
                    "바꾸면 덮어쓰지 않는다. fit=poor 는 가장 가까운 페이지를 골랐지만 주제가 많이 어긋난다는 뜻이다.",
           "pages": rows}
    path.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def lookup(rows: list[dict], keyword: str, question: str, valid_files: list[str] | None = None) -> dict | None:
    """그 질문의 담당 페이지 줄. 페이지가 더는 없으면(valid_files 밖) 없는 것으로 본다."""
    key = question_key(question)
    if not key:
        return None
    valid = {norm_path(f) for f in valid_files} if valid_files is not None else None
    for r in rows:
        if question_key(r.get("question")) != key or (r.get("keyword") and keyword and r["keyword"] != keyword):
            continue
        page = norm_path(str(r.get("page") or ""))
        if valid is None or page in valid:
            return {**r, "page": page}
    return None


def all_questions(query_sets: list[dict], keyword: str | None = None) -> list[dict]:
    """`queries.json` 의 첫 질문 전부: [{keyword, category, question, followups}]."""
    out = []
    for qs in query_sets or []:
        if keyword and qs.get("keyword") != keyword:
            continue
        for cat in qs.get("categories") or []:
            for q in cat.get("queries") or []:
                main = q.get("main") if isinstance(q, dict) else q
                if str(main or "").strip():
                    out.append({"keyword": qs.get("keyword") or "", "category": cat.get("name") or "",
                                "question": str(main).strip(),
                                "followups": list(q.get("followups") or []) if isinstance(q, dict) else []})
    return out


def _nearest(question: dict, catalog: list[dict], category_pages: dict | None) -> str:
    """에이전트가 답을 못 줬을 때의 대체: 카테고리 담당 페이지 → 낱말이 가장 많이 겹치는 페이지."""
    files = [c["file"] for c in catalog]
    cat = norm_path(str((category_pages or {}).get(question.get("category") or "") or ""))
    if cat in files:
        return cat
    words = set(re.findall(r"[0-9A-Za-z가-힣]{2,}", " ".join([question["question"], *question.get("followups", [])])))

    def score(c: dict) -> int:
        hay = " ".join([c["title"], *c["headings"], c["opening"]])
        return sum(1 for w in words if w[:2] in hay)

    return max(catalog, key=lambda c: (score(c), -files.index(c["file"])))["file"] if catalog else ""


def ensure_question_pages(*, mapper, config_dir: str | Path, contents: dict[str, str], questions: list[dict],
                          category_pages: dict | None = None) -> tuple[list[dict], list[dict]]:
    """담당 페이지가 아직 없는 질문만 짝지어 저장한다. 반환: (전체 표, 이번에 새로 짝지은 줄).

    `mapper(questions, pages) -> list[dict]` 는 질문 에이전트 호출이다(없거나 실패하면 Python 이 가장 가까운 페이지를
    고르고 `source="fallback"` 으로 남긴다 — 사이클은 멈추지 않는다). `questions` 는 `all_questions()` 형식이다.
    사람이 고친 줄(`source="manual"`)과 이미 짝이 있는 줄은 건드리지 않는다.
    """
    catalog = page_catalog(contents)
    files = [c["file"] for c in catalog]
    rows = load_map(config_dir)
    todo, seen = [], set()
    for q in questions or []:
        k = (q.get("keyword") or "", question_key(q.get("question")))
        have = lookup(rows, q.get("keyword") or "", q["question"], files)
        # 에이전트가 답하지 못해 임시로 채운 줄(fallback)은 다음 실행에서 다시 묻는다
        if k[1] and k not in seen and (not have or have.get("source") == "fallback"):
            seen.add(k)
            todo.append({"keyword": q.get("keyword") or "", "category": q.get("category") or "",
                         "question": str(q["question"]).strip(), "followups": list(q.get("followups") or [])})
    if not todo or not catalog:
        return rows, []
    answers: dict[str, dict] = {}
    if mapper is not None:
        try:
            for m in mapper(todo, catalog) or []:
                answers[question_key(m.get("question"))] = m
        except Exception as e:  # noqa: BLE001 — 짝짓기 실패가 주간 사이클을 멈추면 안 된다
            print(f"    질문-페이지 짝짓기 실패({type(e).__name__}: {str(e)[:120]}) — 가장 가까운 페이지로 대체", flush=True)
    stamp = datetime.now(_KST).strftime("%Y-%m-%d")
    added = []
    for q in todo:
        a = answers.get(question_key(q["question"])) or {}
        page = norm_path(str(a.get("page") or ""))
        source = "agent"
        if page not in files:  # 답이 없거나 없는 파일을 적음 → 가장 가까운 페이지로
            page, source = _nearest(q, catalog, category_pages), "fallback"
            a = {}
        added.append({"keyword": q["keyword"], "category": q["category"], "question": q["question"], "page": page,
                      "intent": a.get("intent") or "", "fit": a.get("fit") or ("good" if source == "agent" else ""),
                      "reason": a.get("reason") or ("에이전트 답 없음 — 카테고리 담당 페이지/낱말 겹침으로 고름"
                                                    if source == "fallback" else ""),
                      "new_page_suggestion": (a.get("new_page_suggestion") or "") if a.get("fit") == "poor" else "",
                      "source": source, "mapped_at": stamp})
    new_keys = {question_key(x["question"]) for x in added}
    # 사람이 고친 줄은 페이지가 그대로 있는 한 `todo` 에 들지 않으므로 여기서 지워지지 않는다
    rows = [r for r in rows if question_key(r.get("question")) not in new_keys] + added
    save_map(config_dir, rows)
    return rows, added


def site_scope(summary: list[dict], keyword: str, tried: bool, min_sample: int) -> tuple[str, str]:
    """이번 주 수정 범위: ("site" | "page", 근거).

    그 키워드의 **어느 카테고리에서도** 우리 사이트가 인용·추천·언급된 적이 없으면 페이지 내용 이전에 AI 가 사이트
    자체를 못 찾는 것으로 보고, 메인·`llms.txt`·`sitemap.xml` 을 전체 검토한다("site"). 이미 한 번 그렇게 했는데도
    다시 뽑혔으면(`tried`) 담당 페이지를 고친다("page"). 표본이 `min_sample` 미만이면 판단하지 않는다("page").
    """
    rows = [s for s in summary or [] if s.get("keyword") == keyword]
    n = sum(int(s.get("n") or 0) for s in rows)
    if not rows or n < min_sample:
        return "page", f"표본 {n}회 — 사이트 전체 판단을 하기엔 부족"
    seen = sum(float(s.get(k) or 0) for s in rows for k in ("citation_rate", "recommendation_rate", "mention_rate"))
    if seen > 0:
        return "page", "이 키워드의 다른 질문에서는 우리 사이트가 인용·추천·언급됨 — 이 질문의 담당 페이지 문제로 봄"
    if tried:
        return "page", ("사이트 전체(메인·llms.txt·sitemap.xml)는 이미 손봤는데도 인용·추천·언급 0% — "
                        "이번에는 담당 페이지를 고침")
    return "site", (f"이 키워드의 모든 카테고리에서 인용·추천·언급 0%(테스트 {n}회) — AI 가 사이트 자체를 못 찾는 "
                    "것으로 보고 메인·llms.txt·sitemap.xml 을 전체 검토")


def site_inventory(contents: dict[str, str], home: str = "index.html") -> list[dict]:
    """사이트 전체 검토용 사실표: 페이지마다 사이트맵·llms.txt·메인 링크에 올라 있는지(Python 이 센다)."""
    sitemap, llms, main = contents.get("sitemap.xml") or "", contents.get("llms.txt") or "", contents.get(home) or ""
    hrefs = set(re.findall(r'href="([^"#?]+)', main))
    out = []
    for c in page_catalog(contents):
        f = c["file"]
        slug = f[:-len("index.html")] if f.endswith("/index.html") else f
        names = {f, "/" + f, slug, "/" + slug, slug.rstrip("/"), "/" + slug.rstrip("/")} - {"", "/"}
        tail = "/" + slug if slug != home else "/"
        out.append({"file": f, "title": c["title"],
                    "in_sitemap": (tail + "<" in sitemap) or (tail.rstrip("/") + "<" in sitemap) if f != home
                    else bool(re.search(r"<loc>[^<]*/(?:index\.html)?</loc>", sitemap)),
                    "in_llms_txt": f == home or any(n in llms for n in names if len(n) > 1),
                    "linked_from_home": f == home or bool(names & hrefs)})
    return out
