"""페이지 원문 분석 도구 — LLM 없이 표준 파이썬으로만 동작한다(Step 0·에디터 입력 준비).

주간 4단계 선형 구조에서 '이번 주 공략 카테고리'의 **1등 경쟁 페이지 1건**만 골라 끝까지 읽고,
우리 페이지도 같은 형식으로 구조화해 플래너·에디터가 나란히 비교하게 한다.
1) 선정(`category_targets`): 카테고리의 질문 의도(인용형=가장 많이 인용된 페이지 / 추천형=1순위로 추천된
   병원 페이지)에 맞는 1등 페이지 하나를 고른다. 그 카테고리에 쓸 수 있는 URL이 없으면 다른 카테고리로
   대체하지 않고 사유를 돌린다(보고서에 그대로 적힌다).
2) 읽기(`fetch_competitor_pages`) → `parse_page_structure`: 제목·h1~h4 100개·표 20개·FAQ 30개·본문 30,000자.
3) 우리 페이지(`own_page_structures`): 같은 형식으로 뽑아 격차를 구조로 비교한다.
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
                        brand_domains: list[str] | None, per_category: int) -> tuple[list[dict], list[str]]:
    """(선택된 대상 목록, 선정 사유 메모). 메모에는 페이지가 없어 대체한 이유를 남긴다."""
    seg = f"{pattern.get('keyword', '')} / {pattern.get('category', '')}".strip(" /")
    urls = _usable(pattern.get("top_source_urls"), brand_domains)
    intent, basis = classify_intent(pattern.get("category", ""), summary_row, pattern)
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


def category_targets(pattern: dict, summary: list[dict] | None = None, brand_domains: list[str] | None = None,
                     per_category: int = 1) -> tuple[list[dict], list[str]]:
    """카테고리(pattern) **1개**에 대한 분석 대상과 선정 메모. 주간 파이프라인이 '이번 주 공략 카테고리'에만 쓴다.

    반환: (선정된 대상 목록, 메모 목록). 대상이 없으면 메모에 이유(우리 도메인뿐·추천 병원 페이지 미수집 등)가 남는다.
    """
    rates = {(s.get("keyword"), s.get("category")): s for s in (summary or [])}
    chosen, notes = _select_for_category(pattern, rates.get((pattern.get("keyword"), pattern.get("category"))),
                                        brand_domains, per_category)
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
                "count", "category_notes", "sections", "questions")
        pages.append({**page, **{k: t[k] for k in keep if k in t},
                      "url": url, "domain": page["domain"] or t.get("domain", ""),
                      "title": page["title"] or (t.get("title") or ""),
                      **({'read_url': read} if read != url else {})})
    return pages


def competitor_page_brief(page: dict, max_text: int = 4000) -> dict:
    """LLM 입력용 축약본: 구조(소제목·표·FAQ·본문 길이)는 그대로 두고 본문은 앞부분만 넘긴다.

    플래너·에디터가 '이번 주 공략 카테고리의 1등 페이지'를 직접 보고 고치게 하되, 30,000자 전문을
    매 호출에 다시 넣어 토큰을 쓰지 않게 한다.
    """
    keep = ("label", "selection_reason", "intent", "intent_basis", "clinic", "note", "url", "domain",
            "title", "description", "stats", "blocks")
    brief = {k: page[k] for k in keep if page.get(k) not in (None, "", [], {})}
    if page.get("headings"):
        brief["headings"] = [h.get("text") if isinstance(h, dict) else h for h in page["headings"][:40]]
    if page.get("text"):
        brief["text_head"] = page["text"][:max_text]
    return brief


def own_page_structures(repo, profile: dict, max_files: int = 4, max_text: int = 2500) -> list[dict]:
    """우리 페이지의 구조(제목·소제목·표·FAQ·본문)를 같은 형식으로 뽑아 경쟁 페이지와 나란히 비교하게 한다."""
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
