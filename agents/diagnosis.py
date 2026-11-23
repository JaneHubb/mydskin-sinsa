from __future__ import annotations

import re
import urllib.request

from .base import BaseAgent
from .schemas import Diagnosis


def fetch_competitor_pages(
    competitor_patterns: list[dict],
    exclude_domains: list[str] | None = None,
    max_sites: int = 3,
    timeout: int = 5,
) -> list[dict]:
    """상위 인용 도메인 2~3곳의 실제 홈페이지 제목·소제목·요약을 가져와 비교 분석에 넘긴다(실패 시 빈 목록)."""
    excluded = {d.split("/", 1)[0].casefold() for d in (exclude_domains or []) if d}
    domains: list[str] = []
    for p in competitor_patterns:
        for dom, _cnt in p.get("top_source_domains", []):
            d = dom.strip().casefold()
            if d and d not in excluded and d not in domains:
                domains.append(d)
                if len(domains) >= max_sites:
                    break
        if len(domains) >= max_sites:
            break

    pages: list[dict] = []
    for dom in domains:
        url = f"https://{dom}/"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                html = resp.read(200_000).decode("utf-8", "replace")
            title_m = re.search(r"<title[^>]*>(.*?)</title>", html, re.S | re.I)
            title = re.sub(r"\s+", " ", title_m.group(1)).strip() if title_m else ""
            headings = [
                re.sub(r"<[^>]+>|\s+", " ", h).strip()
                for h in re.findall(r"<h[1-3][^>]*>(.*?)</h[1-3]>", html, re.S | re.I)
            ]
            headings = [h for h in headings if h][:10]
            body = re.sub(r"<(script|style)\b.*?</\1>", " ", html, flags=re.S | re.I)
            text = re.sub(r"<[^>]+>|\s+", " ", body).strip()[:600]
            pages.append({"domain": dom, "url": url, "title": title, "headings": headings, "snippet": text})
        except Exception:
            continue
    return pages


class DiagnosisAgent(BaseAgent):
    """냉정한 GEO·콘텐츠 비교 분석가."""

    name = "diagnosis"
    prompt_file = "diagnosis.md"
    schema = Diagnosis

    def run(
        self,
        summary: list[dict],
        competitor_patterns: list[dict],
        competitor_pages: list[dict] | None = None,
        queries_by_segment: dict[str, list[str]] | None = None,
    ) -> Diagnosis:
        payload: dict = {"summary": summary, "competitor_patterns": competitor_patterns}
        if queries_by_segment:
            payload["queries_by_segment"] = queries_by_segment
        if competitor_pages:
            payload["competitor_pages"] = competitor_pages
        d: Diagnosis = self._call(payload)
        # 수치는 LLM 출력이 아니라 수집 데이터로 덮어쓴다(환각 방지). 표본 없는 구간은 버린다.
        truth = {(s["keyword"], s["category"]): s for s in summary}
        kept = []
        for w in d.weaknesses:
            s = truth.get((w.keyword, w.category))
            if s:
                kept.append(w.model_copy(update={k: float(s[k]) for k in ("citation_rate", "recommendation_rate", "mention_rate")}))
        return Diagnosis(weaknesses=kept)
