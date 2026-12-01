"""Planner용 경쟁 페이지 선정·원문 구조 파싱 — LLM 없이 표준 파이썬으로만 동작한다(Step 0·에디터 입력 준비).

주간 4단계 선형 구조에서 '이번 주 공략 카테고리(가능하면 그 안의 공략 질문)'의 **1등 경쟁 페이지 1건**만 골라
끝까지 읽고, 우리 페이지도 같은 형식으로 구조화해 플래너·에디터가 나란히 비교하게 한다.
1) 선정(`category_targets`): `target_question` 이 있으면 그 질문에서 1등인 페이지를 먼저 고르고, 그 질문에 쌓인
   경쟁 URL이 없을 때만 카테고리 1등 페이지로 대체한다(대체 사실을 메모에 남긴다). 의도도 함께 본다
   (인용형=가장 많이 인용된 페이지 / 추천형=1순위로 추천된 병원 페이지). 쓸 수 있는 URL이 없으면 다른
   카테고리로 대체하지 않고 사유를 돌린다(보고서에 그대로 적힌다).
2) 구분(`classify_page_kind`): 고른 페이지가 병원 페이지(`clinic`)인지 논문·의료기사·정부·백과(`reference`)인지
   가른다 — clinic 은 구조·레이아웃을, reference 는 의료 내용·근거를 비교한다.
3) 읽기(`fetch_competitor_pages`) → `parse_page_structure`: 제목·h1~h4 100개·표 20개·FAQ 30개·본문 30,000자.
4) 우리 페이지(`own_page_structures`): 같은 형식으로 뽑아 격차를 구조로 비교한다.
5) 이미 받아 둔 `reference` 페이지는 `reference_page_for_searcher` 로 웹 서처에 바로 넘겨 중복 검색을 줄인다.
"""

from __future__ import annotations

import json
import re
import unicodedata
import urllib.request
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urlsplit


UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")

# ----- 질문 의도 -----
_RECOMMEND_HINTS = ("추천", "잘하는", "잘 하는", "어디가", "병원 찾", "병원찾", "순위", "베스트", "top")
_CITATION_HINTS = ("정보", "비교", "가격", "비용", "부작용", "주의", "원리", "효과", "후기", "차이", "뭐야", "무엇", "왜")

# 병원 상세 페이지 대신 먼저 인용되는 포털·SNS·블로그 플랫폼. 마지막 순위로 미룬다(배제하지는 않음).
GENERIC_PORTALS = {
    "namu.wiki", "wikipedia.org", "ko.wikipedia.org", "en.wikipedia.org", "youtube.com", "youtu.be",
    "instagram.com", "facebook.com", "threads.com", "x.com", "twitter.com", "blog.naver.com",
    "m.blog.naver.com", "cafe.naver.com", "post.naver.com", "m.post.naver.com", "news.naver.com",
    "n.news.naver.com", "tistory.com", "brunch.co.kr", "medium.com", "blog.me", "smartstore.naver.com",
    "booking.naver.com", "place.naver.com", "map.naver.com", "kakao.com", "tiktok.com",
}
_CLINIC_WORDS = re.compile(r"(clinic|derma|skin|hospital|피부과|의원|clinic)", re.I)
_RANK_PREFIX = re.compile(r"^\s*\d+\s*(?:위|순위)?\s*[.)]?\s*")

# '병원 페이지'가 아니라 '근거 자료'로 읽어야 하는 페이지 — 논문·의료기사·정부·백과.
# 이런 페이지는 구조를 베끼는 대상이 아니라, 우리 페이지에 없는 의료 사실·기전·안전성 내용을 확인해 인용할 출처다.
REFERENCE_DOMAINS = {
    # 논문·학술
    "pubmed.ncbi.nlm.nih.gov", "pmc.ncbi.nlm.nih.gov", "ncbi.nlm.nih.gov", "nlm.nih.gov", "doi.org",
    "dailymed.nlm.nih.gov", "koreamed.org", "synapse.koreamed.org", "kci.go.kr", "riss.kr", "dbpia.co.kr",
    "scholar.google.com", "arxiv.org", "nejm.org", "jamanetwork.com", "bmj.com", "thelancet.com",
    "nature.com", "sciencedirect.com", "link.springer.com", "springer.com", "onlinelibrary.wiley.com",
    "mdpi.com", "frontiersin.org", "journals.plos.org", "cochranelibrary.com",
    # 의료 전문 매체·의학 정보 사이트
    "medicaltimes.com", "kormedi.com", "hidoc.co.kr", "dailymedi.com", "medicalnews.co.kr", "doctorsnews.net",
    "health.chosun.com", "healthline.com", "mayoclinic.org", "webmd.com", "msdmanuals.com", "medicalxpress.com",
    # 정부·공공기관
    "who.int", "cdc.gov", "nih.gov", "mfds.go.kr", "mohw.go.kr", "hira.or.kr", "kdca.go.kr",
    "health.kdca.go.kr", "amc.seoul.kr",
    # 백과
    "namu.wiki", "wikipedia.org", "ko.wikipedia.org", "en.wikipedia.org",
    # 뉴스
    "news.naver.com", "n.news.naver.com", "yna.co.kr", "news.kbs.co.kr", "biz.chosun.com",
}
_REFERENCE_HOST_SUFFIXES = (".gov", ".go.kr", ".edu", ".ac.kr", ".edu.au")
# 논문·기사를 대신하는 차단화면(수집 실패)을 걸러내는 표시.
BLOCK_MARKERS = ("recaptcha", "captcha", "access denied", "403 forbidden", "just a moment",
                 "attention required", "enable javascript and cookies", "cf-error", "cloudflare",
                 "비정상적인 접근")


def _norm_key(s: str) -> str:
    """비교용 정규화: NFKC·소문자·공백/구두점 제거. '1위 A피부과' → 'a피부과'."""
    s = unicodedata.normalize("NFKC", s or "")
    s = _RANK_PREFIX.sub("", s)
    return re.sub(r"[\s\-_·ㆍ.,:;()\[\]'\"·]+", "", s).casefold()


def _host(url: str) -> str:
    return urlsplit(url).netloc.lower().removeprefix("www.")


def _is_generic(url: str) -> bool:
    host = _host(url)
    return any(host == g or host.endswith("." + g) for g in GENERIC_PORTALS)


def classify_page_kind(url: str, title: str = "") -> str:
    """고른 경쟁 페이지의 종류: `reference`(논문·의료기사·정부·백과) 또는 `clinic`(병원·피부과 페이지).

    `reference` 는 구조를 베낄 대상이 아니라 **확인해 인용할 근거 출처**다(프롬프트가 비교 기준을 바꾼다).
    도메인·호스트로만 판단해 재현 가능하게 둔다(제목은 참고용으로만 받는다).
    """
    host = _host(url)
    if not host:
        return "clinic"
    if any(host == d or host.endswith("." + d) for d in REFERENCE_DOMAINS):
        return "reference"
    if host.endswith(_REFERENCE_HOST_SUFFIXES) or "pubmed" in host or "doi.org" in host:
        return "reference"
    return "clinic"


def reference_page_for_searcher(page: dict | None, min_chars: int = 300,
                                max_text: int = 15000) -> dict | None:
    """이미 받아 둔 `reference`(논문·기사) 페이지를 웹 서처가 바로 근거로 쓸 수 있는 형태로 돌린다.

    조건: `page_kind == "reference"` 이고 본문이 `min_chars`자 이상이며, reCAPTCHA·403 같은 차단화면이 아님.
    하나라도 어긋나면 None — 파이프라인은 평소처럼 `WebSearch` + `WebFetch` 로 근거를 모은다.
    논문은 결과·안전성·한계가 뒤쪽에 있어 앞 6,000자(초록·서론)만으로는 근거를 뽑기 어렵다 — 15,000자까지 넘기고,
    그래도 잘렸으면 `text_truncated` 로 알려 웹 서처가 필요한 부분만 다시 열게 한다.
    """
    if not page or page.get("page_kind") != "reference":
        return None
    text = str(page.get("text") or "").strip()
    if len(text) < min_chars:
        return None
    if any(m in f"{page.get('title') or ''} {text}".casefold() for m in BLOCK_MARKERS):
        return None
    return {"url": page.get("url", ""), "domain": page.get("domain", ""), "title": page.get("title", ""),
            "page_kind": "reference", "fetched": True, "text": text[:max_text],
            "text_truncated": len(text) > max_text or bool(page.get("text_truncated")),
            "stats": page.get("stats") or {}, "selection_scope": page.get("selection_scope", "category")}


# 수집에 실패한 페이지를 '1등 경쟁 페이지'로 비교하지 않기 위한 기준. 차단 화면·자바스크립트 전용 페이지는
# 본문이 수십~수백 자뿐이고 소제목·표·FAQ가 없다(예: reCAPTCHA 82자, 로딩 문구만 있는 91자 페이지).
USABLE_MIN_TEXT = 200
BLOCK_PAGE_MAX_TEXT = 2000  # 차단 화면은 짧다 — 긴 정상 본문 속의 'captcha' 같은 단어로 오판하지 않는다


def page_usable(page: dict | None) -> tuple[bool, str]:
    """읽어 온 경쟁 페이지가 비교에 쓸 만한가 — (쓸 수 있음, 못 쓰는 이유). LLM 없이 구조·길이로만 판단한다.

    못 쓰는 경우: ① 본문이 `BLOCK_PAGE_MAX_TEXT`자 미만이면서 차단 화면 표시(reCAPTCHA·403 등)가 있다
    ② 본문이 `USABLE_MIN_TEXT`자 미만이고 소제목 1개 이하·표·FAQ·목록이 없다(내용이 스크립트로만 그려지는 페이지).
    """
    if not page:
        return False, "본문을 가져오지 못함"
    text = str(page.get("text") or "").strip()
    stats = page.get("stats") or {}
    n = int(stats.get("text_length") or len(text))
    if n < BLOCK_PAGE_MAX_TEXT and any(m in f"{page.get('title') or ''} {text}".casefold() for m in BLOCK_MARKERS):
        return False, f"차단·확인 화면(본문 {n}자)"
    bare = (int(stats.get("headings") or 0) <= 1 and not int(stats.get("tables") or 0)
            and not int(stats.get("faq_questions") or 0) and not int(stats.get("list_items") or 0))
    if n < USABLE_MIN_TEXT and bare:
        return False, f"본문 {n}자·구조 없음(스크립트로만 그려지는 페이지로 보임)"
    return True, ""


def classify_intent(category: str, summary_row: dict | None = None,
                    pattern: dict | None = None) -> tuple[str, str]:
    """(의도, 근거). 의도: most_recommended(추천형) | most_cited(인용형).

    1) 카테고리 이름이 가장 확실한 신호다(예: '병원 추천' → 추천형, '가격·비용' → 인용형).
    2) 이름으로 못 가르면 그 카테고리의 추천률/인용률, 추천 경쟁사 존재 여부로 판단한다.
    """
    name = (category or "").strip()
    if any(h in name.casefold() for h in _RECOMMEND_HINTS):
        return "most_recommended", "카테고리명(추천형)"
    if any(h in name.casefold() for h in _CITATION_HINTS):
        return "most_cited", "카테고리명(인용형)"
    if summary_row:
        rec = float(summary_row.get("recommendation_rate") or 0)
        cit = float(summary_row.get("citation_rate") or 0)
        if rec > cit:
            return "most_recommended", "추천률>인용률"
    if pattern and pattern.get("top_competitors"):
        return "most_recommended", "추천 경쟁사 존재"
    return "most_cited", "기본값(정보성)"


def _match_clinic_url(clinic: str, urls: list[dict]) -> dict | None:
    """추천된 병원 이름이 제목·도메인·경로에 나타나는 인용 URL을 찾는다(긴 이름 우선)."""
    key = _norm_key(clinic)
    if len(key) < 2:
        return None
    for u in urls:
        if key in _norm_key(u.get("title", "")) or key in _norm_key(_host(u["url"])) or key in _norm_key(u["url"]):
            return u
    # 병원명이 로마자 도메인으로만 적힌 경우: 이름의 첫 토큰(2자 이상)으로 한 번 더 본다
    for tok in re.split(r"\s+", (clinic or "").strip()):
        t = _norm_key(tok)
        if len(t) < 2 or t in {"피부과", "의원", "클리닉", "피부과의원"}:
            continue
        for u in urls:
            if t in _norm_key(u.get("title", "")) or t in _norm_key(_host(u["url"])):
                return u
    return None


def _citation_rank(urls: list[dict]) -> list[dict]:
    """인용형 카테고리 우선순위: 병원 상세 페이지 > 포털/블로그, 상세 경로 > 루트, 자주 인용될수록 위."""
    def score(u: dict) -> tuple:
        path = urlsplit(u["url"]).path.strip("/")
        depth = path.count("/") + (1 if path else 0)
        s = 0
        s -= 3 if _is_generic(u["url"]) else 0
        s += 2 if path else 0
        s += min(depth, 2)
        s += 1 if _CLINIC_WORDS.search(u["url"] + " " + (u.get("title") or "")) else 0
        return (-(s + 0.5 * min(int(u.get("count") or 0), 3)), -int(u.get("count") or 0), u["url"])

    return sorted(urls, key=score)


def _usable(urls: list[dict], brand_domains: list[str] | None) -> list[dict]:
    from collector.storage import is_brand_url

    out = []
    for u in urls or []:
        url = (u.get("url") or "").strip()
        if not url.startswith("http") or u.get("own") or is_brand_url(url, brand_domains):
            continue
        out.append({**u, "url": url, "domain": u.get("domain") or _host(url),
                    "count": int(u.get("count") or 0)})
    return out


def _select_for_category(pattern: dict, summary_row: dict | None,
                        brand_domains: list[str] | None, per_category: int,
                        intent_override: tuple[str, str] | None = None) -> tuple[list[dict], list[str]]:
    """(선택된 대상 목록, 선정 사유 메모). 메모에는 페이지가 없어 대체한 이유를 남긴다."""
    seg = f"{pattern.get('keyword', '')} / {pattern.get('category', '')}".strip(" /")
    urls = _usable(pattern.get("top_source_urls"), brand_domains)
    # 질문별로 정해 둔 유형(인용/추천)이 있으면 카테고리 이름으로 짐작한 값보다 먼저다
    intent, basis = intent_override or classify_intent(pattern.get("category", ""), summary_row, pattern)
    notes: list[str] = []
    chosen: list[dict] = []

    if intent == "most_recommended":
        clinics = _ranked_clinics(pattern)[:per_category]
        used: set[str] = set()
        for pos, (clinic, cnt, score, avg_rank) in enumerate(clinics, start=1):
            hit = _match_clinic_url(clinic, [u for u in urls if u["url"] not in used])
            detail = f"{cnt}회 추천" + (f"·평균 {avg_rank}위" if avg_rank is not None else "") + f"·순위 점수 {score}점"
            if hit:
                used.add(hit["url"])
                chosen.append({**hit, "label": seg, "selection_reason": "most_recommended",
                               "intent": intent, "intent_basis": basis, "clinic": clinic,
                               "rank_score": score, "avg_rank": avg_rank,
                               "note": f"'{clinic}'이(가) 이 카테고리에서 {detail}으로 추천 상위 {pos}번째 병원의 페이지"})
            else:
                notes.append(f"추천 병원 '{clinic}'({detail})의 페이지가 수집된 인용 URL에 없음"
                             f" → 같은 카테고리 상위 인용 페이지로 대체")
        if not chosen:  # 추천 병원 페이지를 하나도 못 찾으면 '추천을 만든 근거 페이지'로 대체
            for u in _citation_rank(urls)[:per_category]:
                chosen.append({**u, "label": seg, "selection_reason": "most_cited_fallback_for_recommendation",
                               "intent": intent, "intent_basis": basis, "clinic": "",
                               "note": "추천형 카테고리이지만 추천 병원 페이지를 못 찾아, 그 추천의 근거로 인용된 상위 페이지로 대체"})
    else:
        for u in _citation_rank(urls)[:per_category]:
            chosen.append({**u, "label": seg, "selection_reason": "most_cited",
                           "intent": intent, "intent_basis": basis, "clinic": "",
                           "note": "이 카테고리에서 가장 많이 인용된 상세 페이지"})
        if pattern.get("top_source_urls") and not urls:
            notes.append("이 카테고리의 인용 URL이 모두 우리 도메인이라 분석할 경쟁 페이지가 없음")
    for c in chosen:  # 병원 페이지(clinic)인지 논문·기사(reference)인지 — 비교 기준이 달라진다
        c["page_kind"] = classify_page_kind(c.get("url", ""), c.get("title") or "")
    return chosen, notes


def _ranked_clinics(pattern: dict) -> list[tuple[str, int, int, float | None]]:
    """추천형 카테고리의 병원 후보 [(이름, 테스트 횟수, 순위 점수, 평균 순위)], 1등이 앞.

    `top_competitors_ranked`(순위 가중)가 있으면 그 순서를, 없으면 예전 `top_competitors` 순서를 쓴다.
    """
    ranked = pattern.get("top_competitors_ranked") or []
    if ranked:
        return [(str(x.get("clinic") or ""), int(x.get("count") or 0), int(x.get("score") or 0),
                 (round(float(x["avg_rank"]), 2) if x.get("avg_rank") is not None else None))
                for x in ranked if x.get("clinic")]
    return [(str(c), int(n or 0), 0, None) for c, n in (pattern.get("top_competitors") or [])]

def _pct(v: float | None) -> str:
    return f"{float(v or 0) * 100:.1f}%"


def _merge_urls(groups: list[list[dict]]) -> list[dict]:
    """여러 질문(첫 질문·후속 질문)의 인용 URL 목록을 URL 기준으로 합친다 — 인용 횟수는 더하고 많은 순으로 정렬."""
    out: dict[str, dict] = {}
    for urls in groups:
        for u in urls or []:
            url = (u.get("url") or "").strip()
            if not url:
                continue
            item = out.setdefault(url, {**u, "url": url, "count": 0, "sections": {}, "questions": []})
            item["count"] += int(u.get("count") or 0)
            item["title"] = item.get("title") or u.get("title") or ""
            item["own"] = bool(item.get("own") or u.get("own"))
            for sec, n in (u.get("sections") or {}).items():
                item["sections"][sec] = item["sections"].get(sec, 0) + int(n or 0)
            for q in u.get("questions") or []:
                if q not in item["questions"]:
                    item["questions"].append(q)
    return sorted(out.values(), key=lambda u: (-u["count"], u["url"]))


def _merge_ranked(groups: list[list[dict]]) -> list[dict]:
    """여러 질문의 추천 병원 순위 집계를 병원 기준으로 합친다 — 점수·등장 횟수는 더하고 평균 순위는 횟수로 가중."""
    out: dict[str, dict] = {}
    for ranked in groups:
        for c in ranked or []:
            name = str(c.get("clinic") or "").strip()
            if not name:
                continue
            a = out.setdefault(name, {"clinic": name, "count": 0, "score": 0, "_rank_sum": 0.0, "_rank_n": 0})
            n = int(c.get("count") or 0)
            a["count"] += n
            a["score"] += int(c.get("score") or 0)
            if c.get("avg_rank") is not None:
                a["_rank_sum"] += float(c["avg_rank"]) * max(n, 1)
                a["_rank_n"] += max(n, 1)
    merged = sorted(out.values(), key=lambda a: (-a["score"], -a["count"], a["clinic"]))
    return [{"clinic": a["clinic"], "count": a["count"], "score": a["score"],
             "avg_rank": round(a["_rank_sum"] / a["_rank_n"], 2) if a["_rank_n"] else None} for a in merged]


def _question_pattern(pattern: dict, question: str, followups: list[str] | None = None) -> dict | None:
    """카테고리 패턴의 `by_question` 에서 그 질문 **묶음**만 떼어낸 pattern 모양의 dict.

    성적은 대화(첫 질문 + 후속 질문) 단위로 세지만, 인용 URL·추천 병원은 그 출처가 달린 **턴의 질문**에 귀속된다
    (`collector.storage.cited_urls_by_question`). 그래서 첫 질문만 보면 후속 질문 턴에서 인용·추천된 페이지가
    빠진다 — `followups` 를 주면 그 턴들의 집계까지 합쳐 '이 대화에서 1등인 페이지'를 고르게 한다.
    묶음의 어느 질문도 집계에 없으면 None — 호출부는 카테고리 단위로 대체하고 그 사실을 남긴다.
    """
    wanted = [question] + [str(f).strip() for f in (followups or []) if str(f).strip() and str(f).strip() != question]
    hits = [q for w in wanted for q in (pattern.get("by_question") or [])
            if str(q.get("question") or "").strip() == w]
    if not hits:
        return None
    if len(hits) == 1:  # 첫 질문만 집계에 있을 때는 예전과 같은 값을 그대로 돌려준다
        q = hits[0]
        return {"keyword": pattern.get("keyword"), "category": pattern.get("category"),
                "top_competitors": q.get("top_competitors") or [],
                "top_competitors_ranked": q.get("top_competitors_ranked") or [],
                "top_source_urls": q.get("top_source_urls") or [], "by_question": []}
    ranked = _merge_ranked([q.get("top_competitors_ranked") or [] for q in hits])
    if not ranked:  # 순위 가중 집계가 없는 예전 형식: [(병원, 횟수)] 를 그대로 합친다
        counts: dict[str, int] = {}
        for q in hits:
            for clinic, n in q.get("top_competitors") or []:
                counts[str(clinic)] = counts.get(str(clinic), 0) + int(n or 0)
        competitors = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    else:
        competitors = [(c["clinic"], c["count"]) for c in ranked]
    return {"keyword": pattern.get("keyword"), "category": pattern.get("category"),
            "top_competitors": competitors, "top_competitors_ranked": ranked,
            "top_source_urls": _merge_urls([q.get("top_source_urls") or [] for q in hits]), "by_question": []}


def category_targets(pattern: dict, summary: list[dict] | None = None, brand_domains: list[str] | None = None,
                     per_category: int = 1, target_question: str | None = None,
                     followups: list[str] | None = None,
                     intent_override: tuple[str, str] | None = None) -> tuple[list[dict], list[str]]:
    """카테고리(pattern) **1개**에 대한 분석 대상과 선정 메모. 주간 파이프라인이 '이번 주 공략 카테고리'에만 쓴다.

    `target_question` 이 있으면 **그 질문에서 1등인 페이지**를 먼저 고른다(질문마다 인용·추천되는 페이지가 다르다).
    그 질문에 쌓인 경쟁 URL이 없거나 모두 우리 도메인이면 카테고리 1등 페이지로 대체하고, 대체했다는 사실을
    메모리·`selection_scope="category"` 로 남긴다(보고서에 그대로 적힌다).
    반환: (선정된 대상 목록, 메모 목록). 대상이 없으면 메모에 이유(우리 도메인뿐·추천 병원 페이지 미수집 등)가 남는다.
    """
    rates = {(s.get("keyword"), s.get("category")): s for s in (summary or [])}
    seg_row = rates.get((pattern.get("keyword"), pattern.get("category")))
    question = str(target_question or "").strip()
    chosen: list[dict] = []
    notes: list[str] = []
    if question:
        qpat = _question_pattern(pattern, question, followups)
        qchosen, qnotes = (_select_for_category(qpat, seg_row, brand_domains, per_category, intent_override)
                           if qpat else ([], []))
        if qchosen:
            for c in qchosen:
                c.update(question=question, selection_scope="question",
                         note=f"공략 질문 \"{question}\"에서 1등인 페이지 — {c.get('note', '')}".strip(" —"))
            chosen, notes = qchosen, qnotes
        else:
            chosen, notes = _select_for_category(pattern, seg_row, brand_domains, per_category, intent_override)
            for c in chosen:
                c.update(question="", selection_scope="category")
            why = (f"공략 질문 \"{question}\"에 인용·추천된 경쟁 페이지가 수집되지 않아" if qpat
                   else f"공략 질문 \"{question}\"의 질문 단위 집계가 아직 없어")
            notes = [f"{why} 카테고리 1등 페이지로 대체(질문 단위 선정 실패)", *qnotes, *notes]
    else:
        chosen, notes = _select_for_category(pattern, seg_row, brand_domains, per_category, intent_override)
        for c in chosen:
            c.update(question="", selection_scope="category")
    if chosen and notes:
        chosen[0] = {**chosen[0], "category_notes": notes}
    return chosen, notes


def select_competitor_targets(patterns: list[dict], summary: list[dict] | None = None,
                              brand_domains: list[str] | None = None,
                              per_category: int = 1, max_total: int = 5) -> list[dict]:
    """(keyword, category) 카테고리마다 질문 의도에 맞는 분석 대상 페이지를 고른다.

    - 추천형(most_recommended): 그 카테고리에서 **1순위로 가장 많이 추천된** 병원의 페이지. 없으면 인용 페이지로 대체.
    - 인용형(most_cited): 우리 도메인·포털을 뒤로 미루고 가장 많이 인용된 병원/클리닉 상세 URL.
    기본값은 카테고리당 1건(per_category=1) — 2등과 나눠 여러 페이지를 얕게 보지 않고, 카테고리의 1등 페이지 하나를
    끝까지 읽는다. 여러 카테고리가 있으면 한 카테고리에 1건씩 돌아가며 max_total(기본 5)을 넘지 않게 채운다.
    """
    per_seg: list[list[dict]] = []
    for p in patterns or []:
        chosen, notes = category_targets(p, summary=summary, brand_domains=brand_domains, per_category=per_category)
        if chosen and notes:
            chosen[0] = {**chosen[0], "category_notes": notes}
        per_seg.append(chosen)
    out, taken = [], set()
    for round_no in range(max(per_category, 1)):
        for chosen in per_seg:
            if len(out) >= max_total:
                return out
            if round_no < len(chosen) and chosen[round_no]["url"] not in taken:
                taken.add(chosen[round_no]["url"])
                out.append(chosen[round_no])
    return out


# ----- 페이지 원문 파싱 -----
_HEAD_TAGS = {"h1": 1, "h2": 2, "h3": 3, "h4": 4}
_NOISE = {"script", "style", "noscript", "svg", "iframe", "video", "audio", "canvas", "nav",
          "footer", "aside", "form", "select", "button", "template", "dialog", "object", "embed"}


def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").replace("\xa0", " ")).strip()


class _PageParser(HTMLParser):
    """제목·메타·h1~h4·표·dl(FAQ)·목록·JSON-LD·본문 텍스트를 한 번에 모은다.
    script/style/nav/footer/aside/form 같은 잡음은 본문에서 통째로 뺀다."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title = ""
        self.og_title = ""
        self.description = ""
        self.headings: list[tuple[int, str]] = []
        self.tables: list[dict] = []
        self.dl_pairs: list[tuple[str, str]] = []
        self.list_items: list[str] = []
        self.jsonld_raw: list[str] = []
        self.images = [0, 0]  # (전체, alt 없음)
        self.text_parts: list[str] = []
        self._noise: list[str] = []
        self._cap: dict | None = None
        self._capbuf: list[str] = []
        self._table: dict | None = None
        self._table_depth = 0
        self._row: list[str] | None = None
        self._pending_dt: str | None = None

    # -- 캡처 --
    def _open(self, kind: str, end: str, level: int = 0) -> None:
        self._cap, self._capbuf = {"kind": kind, "end": end, "level": level}, []

    def _close(self) -> None:
        cap, text = self._cap, _clean("".join(self._capbuf))
        self._cap, self._capbuf = None, []
        if not cap:
            return
        kind = cap["kind"]
        if kind == "title":
            self.title = self.title or text
        elif kind == "h":
            if text:
                self.headings.append((cap["level"], text[:200]))
        elif kind == "jsonld":
            self.jsonld_raw.append(text)
        elif kind == "caption" and self._table is not None:
            self._table["caption"] = text
        elif kind == "cell" and self._row is not None:
            self._row.append(text[:200])
        elif kind == "dt":
            self._pending_dt = text
        elif kind == "dd":
            if self._pending_dt or text:
                self.dl_pairs.append((self._pending_dt or "", text[:400]))
            self._pending_dt = None
        elif kind == "li":
            if text and len(self.list_items) < 60:
                self.list_items.append(text[:300])

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        if self._noise:
            if tag in _NOISE or tag in ("script", "style"):
                self._noise.append(tag)
            return
        if tag in ("script", "style"):
            if tag == "script" and "ld+json" in a.get("type", "").lower():
                self._open("jsonld", "script")
            else:
                self._noise.append(tag)
            return
        if tag in _NOISE:
            self._noise.append(tag)
            return
        if tag == "meta":
            name = (a.get("name") or a.get("property") or "").lower()
            content = _clean(a.get("content", ""))
            if name in ("description", "og:description") and content and not self.description:
                self.description = content[:400]
            elif name == "og:title" and content and not self.og_title:
                self.og_title = content[:200]
            return
        if tag == "img":
            self.images[0] += 1
            if not a.get("alt", "").strip():
                self.images[1] += 1
            return
        if self._cap is not None:  # 캡처 안쪽 태그는 무시(텍스트는 handle_data 로 모인다)
            return
        if tag == "title":
            self._open("title", "title")
        elif tag in _HEAD_TAGS:
            self._open("h", tag, _HEAD_TAGS[tag])
        elif tag == "table":
            if self._table is not None:
                self._table_depth += 1
            else:
                self._table = {"caption": "", "rows": [], "n_rows": 0, "n_cols": 0}
                self._table_depth = 1
        elif tag == "caption" and self._table is not None:
            self._open("caption", "caption")
        elif tag == "tr" and self._table is not None:
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._open("cell", tag)
        elif tag == "dt":
            self._open("dt", "dt")
        elif tag == "dd":
            self._open("dd", "dd")
        elif tag == "li":
            self._open("li", "li")

    def handle_endtag(self, tag):
        if self._noise:
            if tag == self._noise[-1]:
                self._noise.pop()
            return
        if self._cap is not None:
            if tag == self._cap["end"]:
                self._close()
            return
        if tag == "tr" and self._table is not None and self._row is not None:
            if self._row:
                self._table["rows"].append(self._row)
                self._table["n_rows"] += 1
                self._table["n_cols"] = max(self._table["n_cols"], len(self._row))
            self._row = None
        elif tag == "table" and self._table is not None:
            self._table_depth -= 1
            if self._table_depth <= 0:
                if self._table["n_rows"]:
                    self.tables.append(self._table)
                self._table, self._table_depth = None, 0

    def handle_data(self, data):
        if self._noise:
            return
        if self._cap is not None:
            self._capbuf.append(data)
        elif data.strip():
            self.text_parts.append(data)


def _jsonld_nodes(obj, depth: int = 0):
    """JSON-LD 안의 dict 노드를 재귀적으로 훑는다(깊이 제한)."""
    if depth > 6:
        return
    if isinstance(obj, list):
        for v in obj:
            yield from _jsonld_nodes(v, depth + 1)
    elif isinstance(obj, dict):
        yield obj
        for v in obj.values():
            if isinstance(v, (list, dict)):
                yield from _jsonld_nodes(v, depth + 1)


def _jsonld_summary(raw_items: list[str]) -> tuple[list[str], list[str]]:
    """(구조화 타입 목록, FAQPage 질문 목록)."""
    types: list[str] = []
    questions: list[str] = []
    for raw in raw_items:
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        for node in _jsonld_nodes(data):
            t = node.get("@type")
            for one in (t if isinstance(t, list) else [t]):
                if isinstance(one, str) and one and one not in types:
                    types.append(one)
            if isinstance(t, str) and t in ("FAQPage", "QAPage"):
                for q in node.get("mainEntity") or []:
                    if isinstance(q, dict):
                        name = _clean(str(q.get("name") or ""))
                        if name and name not in questions:
                            questions.append(name[:160])
    return types[:15], questions


def parse_page_structure(html: str, url: str = "", max_text: int = 30000,
                         max_headings: int = 100) -> dict:
    """한 페이지의 전체 내용·구성을 구조화한다(본문은 max_text 자까지 — 기본 30,000자).

    예전 8,000자 절단은 긴 상세 페이지의 하단(가격표·후기·주의사항)을 통째로 버렸다.
    제목·h1~h4 100개·표 20개·FAQ 30개까지 남겨 진단이 페이지 구조를 온전히 보게 한다.
    """
    p = _PageParser()
    try:
        p.feed(html or "")
        p.close()
    except Exception:  # noqa: BLE001 깨진 HTML이어도 모은 만큼 돌려준다
        pass
    body = _clean(" ".join(p.text_parts))
    ld_types, ld_questions = _jsonld_summary(p.jsonld_raw)
    dl_questions = [dt for dt, _dd in p.dl_pairs if dt and ("?" in dt or dt[:1] in ("Q", "q"))]
    faq_questions = list(dict.fromkeys(dl_questions + ld_questions))[:30]
    faq_section = bool(re.search(r"(자주\s*묻는|FAQ|Q\s*&\s*A|Q&A)", body, re.I))
    tables = [{"caption": t["caption"], "n_rows": t["n_rows"], "n_cols": t["n_cols"],
              "sample": t["rows"][:3]} for t in p.tables[:20]]
    blocks = {
        "tables": tables,
        "faq": {"detected": bool(faq_questions) or faq_section, "questions": faq_questions,
                "n_dl_pairs": len(p.dl_pairs), "has_section_heading": faq_section},
        "lists": {"n_items": len(p.list_items), "sample": p.list_items[:8]},
        "jsonld_types": ld_types,
        "images": {"n": p.images[0], "missing_alt": p.images[1]},
    }
    return {
        "url": url,
        "domain": _host(url),
        "title": _clean(p.title or p.og_title or (p.headings[0][1] if p.headings else ""))[:200],
        "description": p.description,
        "headings": [{"level": lv, "text": tx} for lv, tx in p.headings[:max_headings]],
        "blocks": blocks,
        "stats": {
            "text_length": len(body), "headings": len(p.headings), "tables": len(p.tables),
            "faq_questions": len(faq_questions), "list_items": len(p.list_items),
            "jsonld_types": len(ld_types), "images": p.images[0], "images_missing_alt": p.images[1],
        },
        "text": body[:max_text],
        # 본문이 상한에서 잘렸는가 — 잘린 페이지에서 "없다"고 단정하지 않도록 플래너에 알린다.
        "text_truncated": len(body) > max_text,
        "snippet": body[:1200],
    }


def decode_html(data: bytes, charset: str | None = None) -> str:
    """응답 헤더 → 문서 meta charset → UTF-8 → EUC-KR(cp949) 순으로 시도한다."""
    if not isinstance(data, (bytes, bytearray)):
        return str(data)
    raw = bytes(data)
    hinted = charset or ""
    if not hinted:
        m = re.search(rb"charset\s*=\s*[\"']?([\w-]+)", raw[:4096], re.I)
        hinted = m.group(1).decode("ascii", "ignore") if m else ""
    for enc in (hinted, "utf-8-sig", "utf-8", "cp949", "euc-kr", "latin-1"):
        if not enc:
            continue
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "replace")


def reading_url(url: str) -> str:
    """본문을 읽기 좋은 주소로 바꿔준다. 인용된 URL 자체는 그대로 두고 읽을 때만 쓴다.

    네이버 블로그의 blog.naver.com/PostView.naver 는 프레임·JSON 껍데기라 본문이 거의 안 읽힌다.
    같은 글의 모바일 주소(m.blog.naver.com/{blogId}/{logNo})는 본문이 그대로 들어 있다.
    """
    u = urlsplit(url)
    host = u.netloc.lower()
    if host in ("blog.naver.com", "m.blog.naver.com"):
        m = re.search(r"/([A-Za-z0-9_-]{3,})/(\d{6,})", u.path)
        if m:
            return f"https://m.blog.naver.com/{m.group(1)}/{m.group(2)}"
        q = {k: v for k, v in parse_qsl(u.query)}
        if q.get("blogId") and q.get("logNo"):
            return f"https://m.blog.naver.com/{q['blogId']}/{q['logNo']}"
    return url


def http_fetch(url: str, timeout: float = 6, max_bytes: int = 900_000) -> tuple[bytes, str | None]:
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read(max_bytes)
        try:
            charset = resp.headers.get_content_charset()
        except Exception:  # noqa: BLE001
            charset = None
    return data, charset


def fetch_competitor_pages(competitor_patterns: list[dict] | None = None, exclude_domains: list[str] | None = None,
                           max_sites: int = 5, timeout: float = 6, fetcher=None,
                           summary: list[dict] | None = None, max_text: int = 30000,
                           targets: list[dict] | None = None) -> list[dict]:
    """질문 의도별로 고른 경쟁사/참고 페이지의 **실제 상세 URL 전체 내용·구조**를 가져온다(실패한 페이지만 건너뜀).

    fetcher: 테스트·교체용 (url, timeout=...) -> (bytes, charset|None). 기본은 http_fetch.
    targets: 이미 고른 대상(주간 파이프라인의 '이번 주 공략 카테고리' 등). 주면 선정 단계를 건너뛴다.
    """
    if targets is None:
        targets = select_competitor_targets(competitor_patterns or [], summary=summary,
                                            brand_domains=exclude_domains, max_total=max_sites)
    fetch = fetcher or http_fetch
    pages: list[dict] = []
    for t in targets:
        url = t["url"]
        data = charset = None
        read = reading_url(url)
        for candidate in ([read, url] if read != url else [url]):
            try:
                try:
                    data, charset = fetch(candidate, timeout=timeout)
                except TypeError:  # fetcher(url) 만 받는 구현
                    data, charset = fetch(candidate)
                break
            except Exception:  # noqa: BLE001 접속 실패·타임아웃·SSL 오류는 다음 주소(원래 URL)로
                continue
        if not data:
            continue
        page = parse_page_structure(decode_html(data, charset), url, max_text=max_text)
        keep = ("label", "selection_reason", "intent", "intent_basis", "clinic", "note",
                "count", "category_notes", "sections", "questions", "question", "selection_scope", "page_kind")
        kind = t.get("page_kind") or classify_page_kind(url, page["title"] or (t.get("title") or ""))
        pages.append({**page, **{k: t[k] for k in keep if k in t},
                      "url": url, "domain": page["domain"] or t.get("domain", ""),
                      "title": page["title"] or (t.get("title") or ""), "page_kind": kind,
                      **({'read_url': read} if read != url else {})})
    return pages


def competitor_page_brief(page: dict, max_text: int = 4000) -> dict:
    """LLM 입력용 축약본: 구조(소제목·표·FAQ·본문 길이)는 그대로 두고 본문은 앞부분만 넘긴다.

    플래너·에디터가 '이번 주 공략 카테고리의 1등 페이지'를 직접 보고 고치게 하되, 30,000자 전문을
    매 호출에 다시 넣어 토큰을 쓰지 않게 한다.
    """
    keep = ("label", "selection_reason", "intent", "intent_basis", "clinic", "note", "url", "domain",
            "title", "description", "stats", "blocks", "page_kind", "question", "selection_scope")
    brief = {k: page[k] for k in keep if page.get(k) not in (None, "", [], {})}
    if page.get("headings"):
        brief["headings"] = [h.get("text") if isinstance(h, dict) else h for h in page["headings"][:40]]
    if page.get("text"):
        brief["text_head"] = page["text"][:max_text]
    return brief


# 우리 페이지 본문 상한. 경쟁 페이지는 30,000자까지 읽는데 우리 페이지를 2,500자에서 자르면, 페이지 아래쪽에
# 이미 있는 내용을 플래너가 "없음"으로 진단한다(묻혀 있는 항목을 찾으라는 지시와도 어긋난다).
OWN_PAGE_MAX_TEXT = 12000


def own_page_structures(repo, profile: dict, max_files: int = 4, max_text: int = OWN_PAGE_MAX_TEXT) -> list[dict]:
    """우리 페이지의 구조(제목·소제목·표·FAQ·본문)를 같은 형식으로 뽑아 경쟁 페이지와 나란히 비교하게 한다.

    본문이 `max_text` 에서 잘리면 `text_truncated` 가 True 로 붙는다(`parse_page_structure`).
    """
    if repo is None:
        return []
    files: list[str] = []
    for f in (profile.get("focus_pages") or []) + (profile.get("editable_pages") or []):
        if f and f not in files:
            files.append(f)
    home = (profile.get("homepage_url") or "").rstrip("/") + "/"
    out = []
    for f in files[:max_files]:
        try:
            html = repo.read(f)
        except Exception:  # noqa: BLE001 레포 읽기 실패는 그 파일만 건너뛴다
            html = None
        if not html:
            continue
        page = parse_page_structure(html, home + f, max_text=max_text)
        out.append({"file": f, **page})
    return out


# 훑어보기용 페이지의 본문 상한. 실제 사이트는 페이지 본문이 700~5,000자라(2026-12 기준) 이 값이면 사실상
# 모든 페이지가 전문으로 들어간다 — 페이지가 훨씬 길어졌을 때만 앞부분으로 잘린다.
OWN_PAGE_BRIEF_TEXT = 6000


def own_page_overview(repo, files: list[str], profile: dict, detailed: list[str] | None = None,
                      full_text: int = OWN_PAGE_MAX_TEXT, brief_text: int = OWN_PAGE_BRIEF_TEXT) -> list[dict]:
    """플래너에게 보여 줄 **우리 사이트 전체**의 모습 — 수정 가능한 페이지를 하나도 빼지 않고 넘긴다.

    낱말 세기로 미리 4개만 추려 보여 주면, 순위에서 밀린 페이지에 이미 있는 내용을 플래너가 "없음"으로 진단한다.
    그래서 모든 페이지의 제목·소제목·표·FAQ 구조는 다 보여 주고, 본문만 길이를 달리한다:
    `detailed`(낱말 관련도 상위)는 `full_text`자까지(`detail: "full"`), 나머지는 앞 `brief_text`자만
    (`detail: "overview"`). 본문이 잘렸으면 `text_truncated` 가 True 다. 순서는 `files` 그대로.
    """
    if repo is None:
        return []
    deep = set(detailed if detailed is not None else files)
    home = (profile.get("homepage_url") or "").rstrip("/") + "/"
    out = []
    for f in files:
        try:
            html = repo.read(f)
        except Exception:  # noqa: BLE001 레포 읽기 실패는 그 파일만 건너뛴다
            html = None
        if not html:
            continue
        page = parse_page_structure(html, home + f, max_text=full_text if f in deep else brief_text)
        page.pop("snippet", None)  # 본문 앞부분과 겹친다
        out.append({"file": f, "detail": "full" if f in deep else "overview", **page})
    return out


def files_named_in_gaps(gaps: list[str] | None, files: list[str]) -> list[str]:
    """플래너가 격차 줄에 적은 우리 파일들 — 처음 나온 순서대로, 중복 없이. 에디터 후보의 앞자리가 된다.

    격차 줄은 `… / 우리: re2o.html 하단 한 줄 (팩트: F021)` 처럼 파일 경로를 담는다. 긴 경로부터 맞춰
    `re2o-consultation-guide/index.html` 을 `index.html` 로 잘못 세지 않는다. 목록에 없는 파일명은 무시한다.
    """
    by_length = sorted({str(f) for f in files if f}, key=len, reverse=True)
    found: list[tuple[int, int, str]] = []
    for i, gap in enumerate(gaps or []):
        text = str(gap)
        for f in by_length:
            pos = text.find(f)
            if pos >= 0:
                found.append((i, pos, f))
                text = text.replace(f, " " * len(f))
    out: list[str] = []
    for _, _, f in sorted(found):
        if f not in out:
            out.append(f)
    return out


def category_page(profile: dict | None, target: dict | None) -> str:
    """이번 공략 카테고리의 **담당 페이지** — `site_profile.json` 의 `category_pages`({"카테고리": "파일"})에서 찾는다.

    정보성 글이 메인·시술 안내 페이지에 계속 쌓이지 않도록, 카테고리마다 그 주제만 다루는 페이지를 하나씩 정해
    두고 자세한 설명은 그 페이지에 쓴다(한 페이지가 한 주제에 답해야 AI 답변의 출처로 쓰이기도 쉽다).
    지정이 없거나 그 파일이 수정 가능 목록에 없으면 빈 문자열 — 그때는 예전처럼 관련도 순으로 고른다.
    """
    from .prechecks import editable_files, norm_path

    pages = (profile or {}).get("category_pages") or {}
    f = norm_path(str(pages.get(str((target or {}).get("category") or "")) or "")) if pages else ""
    return f if f and f in editable_files(profile or {}) else ""


# ----- 에디터 후보 파일 순위(Step 3 입력 준비) -----
# 한 주에 파일 1개만 고치므로 에디터에게 모든 수정 가능 파일의 **전문**을 넘길 수는 없다(토큰). 수정 가능한 파일은
# 전부 로컬에서 읽어 두고(비용 0), 공략 대상과의 관련도로 줄 세워 상위 몇 개만 후보로 넘긴다. 결정적으로(LLM 없이)
# 고르므로 같은 입력이면 같은 후보가 나온다.
EDITOR_CANDIDATE_LIMIT = 4
_TOKEN = re.compile(r"[0-9A-Za-z가-힣]{2,}")


# 질문 문장의 낱말은 조사가 붙어 있어 페이지 본문과 그대로는 맞지 않는다('리투오가' ≠ '리투오').
# 흔한 조사·어미를 떼고(남는 말이 2자 이상일 때만), 어느 페이지에나 나오는 말은 관련도 계산에서 뺀다.
_PARTICLES = ("인가요", "에서는", "으로는", "보다는", "이라고", "에서", "으로", "보다", "에게", "까지", "부터", "처럼",
              "이야", "이나", "이란", "은", "는", "이", "가", "을", "를", "의", "에", "도", "로", "와", "과", "야", "요")
_STOPWORDS = {"요즘", "이렇게", "그렇게", "정말", "진짜", "기존", "거야", "건가", "좋은", "어떤", "어떻게", "얼마", "무엇",
              "뭐야", "왜", "그리고", "하는", "있는", "있어", "있나", "되는", "해야", "하면", "보통", "경우", "때문"}


def _stem(word: str) -> str:
    """낱말 끝의 조사·어미 하나를 뗀다 — 떼고 남는 말이 2자 미만이면 그대로 둔다('효과' 를 '효' 로 만들지 않는다)."""
    for p in _PARTICLES:
        if word.endswith(p) and len(word) - len(p) >= 2:
            return word[: -len(p)]
    return word


def _target_tokens(target: dict | None) -> list[str]:
    """공략 대상(키워드·카테고리·공략 질문 묶음)에서 파일 관련도 비교용 낱말을 뽑는다.

    '가격·비용' → '가격','비용' / '리투오가' → '리투오' / '스킨부스터보다' → '스킨부스터'. 조사를 떼고, 어느
    페이지에나 나오는 말('요즘','정말' 등)은 뺀다. 후속 질문(`followups`)도 같은 대화라 함께 본다.
    """
    t = target or {}
    text = " ".join([str(t.get(k) or "") for k in ("keyword", "category", "target_question")]
                    + [str(f) for f in (t.get("followups") or [])])
    seen: list[str] = []
    for raw in _TOKEN.findall(text):
        w = _stem(raw)
        if len(w) >= 2 and w not in _STOPWORDS and raw not in _STOPWORDS and w not in seen:
            seen.append(w)
    return seen


def rank_editable_pages(profile: dict, contents: dict[str, str] | None = None,
                        target: dict | None = None, limit: int = EDITOR_CANDIDATE_LIMIT) -> list[str]:
    """에디터가 고를 수 있는 후보 파일(최대 `limit`개)을 순위대로 돌린다 — `focus_pages` 먼저, 그다음 관련도 순.

    문서 파일(`doc_files` — 저장소의 README.md 등)은 후보에서 뺀다: 환자도 AI 답변 엔진도 읽지 않는 파일이라
    고쳐도 인용·추천에 영향이 없고, 주제어가 많이 나와 관련도만 높게 잡혀 후보 자리를 차지한다.

    관련도 = 공략 대상 토큰이 파일 경로·본문(앞 40,000자)에 나오는 횟수 합. 전부 0이면 프로필 순서를 지킨다.
    이 목록이 그대로 플래너·에디터에 넘어가는 '우리 페이지'(own_pages)와 `editable_pages` 가 되므로,
    두 단계가 같은 후보 집합을 본다.
    """
    from .prechecks import editable_files, norm_path

    docs = {norm_path(f) for f in (profile.get("doc_files") or [])}
    files = [f for f in editable_files(profile) if f not in docs]
    focus = [f for f in (profile.get("focus_pages") or []) if f in files]
    home = category_page(profile, target)  # 이 카테고리의 정보성 글을 담기로 정해 둔 페이지 → 맨 앞
    if home in files:
        focus = [home] + [f for f in focus if f != home]
    tokens = _target_tokens(target)
    contents = contents or {}

    def score(f: str) -> int:
        text = (f + "\n" + str(contents.get(f) or "")[:40000]).casefold()
        return sum(text.count(t.casefold()) for t in tokens)

    order = {f: i for i, f in enumerate(files)}
    ranked = sorted(files, key=lambda f: (0 if f == home else 1 if f in focus else 2, -score(f), order[f]))
    return ranked[:max(limit, 1)]
