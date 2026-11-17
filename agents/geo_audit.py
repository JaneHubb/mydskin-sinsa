"""GEO/색인 기본 점검과 결정적(LLM 없이 팩트만으로 만드는) 초기 수정안."""
from __future__ import annotations

import json
import re
from datetime import date
from urllib.parse import urljoin, urlsplit

from .normalize import DAY_TOKEN, times
from .prechecks import strip_tags

_IMG = re.compile(r"<img\b[^>]*>", re.I)
_ALT = re.compile(r"\balt\s*=\s*(['\"])\s*\S[^'\"]*\1", re.I)
_SEMANTIC = re.compile(r"<(main|article|section|nav|header|footer)\b", re.I)


def _finding(check, file, severity, detail, auto_fixable=False):
    return {"check": check, "file": file, "severity": severity, "detail": detail, "auto_fixable": auto_fixable}


_SCHEMA_DAY = {"monday": "Monday", "tuesday": "Tuesday", "wednesday": "Wednesday", "thursday": "Thursday",
               "friday": "Friday", "saturday": "Saturday", "sunday": "Sunday"}
_TIME_RANGE = r"(\d{1,2}(?::\d{2})?\s*[–~\-]\s*\d{1,2}(?::\d{2})?)"


def _iter_ld(html: str):
    for m in re.finditer(r"<script[^>]*application/ld\+json[^>]*>(.*?)</script>", html, re.S | re.I):
        try:
            yield json.loads(m.group(1))
        except ValueError:
            continue


def _walk(node):
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from _walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk(v)


def locate_hours_mismatch(text_or_html: str, key: str, canonical_value: str) -> list[str]:
    """한 파일 안에서 정본과 다른 요일 시간/공휴일 표기를 찾아 짧은 근거 문자열 목록으로 돌려준다."""
    hits: list[str] = []
    plain = re.sub(r"\s+", " ", strip_tags(re.sub(r"<(script|style)\b.*?</\1>", " ", text_or_html, flags=re.S | re.I)))
    day = DAY_TOKEN.get(key)
    want = times(canonical_value)
    if key in _SCHEMA_DAY and day and want:
        # 본문: '금' / '금요일' / '월·목·금' 다음 40자 안의 시간 범위
        label = rf"(?:{day}요일|(?<![가-힣]){day}(?![가-힣]))"
        for m in re.finditer(label + r"[^0-9]{0,40}?" + _TIME_RANGE, plain):
            if times(m.group(1)) != want:
                hits.append(plain[max(0, m.start() - 12): m.end()].strip())
        # JSON-LD openingHoursSpecification
        for ld in _iter_ld(text_or_html):
            for n in _walk(ld):
                days = n.get("dayOfWeek")
                days = days if isinstance(days, list) else [days]
                if any(str(d).endswith(_SCHEMA_DAY[key]) for d in days if d) and n.get("closes"):
                    if times(f"{n.get('opens')}-{n.get('closes')}") != want:
                        hits.append(f"JSON-LD {_SCHEMA_DAY[key]} {n.get('opens')}–{n.get('closes')}")
    elif key == "holiday" and re.search(r"휴진|휴무", canonical_value):
        for m in re.finditer(r"공휴일.{0,40}", plain):
            seg = m.group(0)
            if "진료" in seg and not re.search(r"휴진|휴무", seg):
                hits.append(seg.strip())
    return hits


def audit_site(repo, profile: dict, http, brand_facts: dict | None = None) -> list[dict]:
    out: list[dict] = []
    base = profile["deploy"]["base_url"]
    files = set(repo.list_files())
    for page in profile.get("editable_pages", []):
        html = repo.read(page) or ""
        imgs = _IMG.findall(html)
        no_alt = [i for i in imgs if not _ALT.search(i)]
        if no_alt:
            out.append(_finding("img_alt_missing", page, "medium", f"alt 없는 이미지 {len(no_alt)}개"))
        text = re.sub(r"\s+", " ", strip_tags(re.sub(r"<(script|style)\b.*?</\1>", " ", html, flags=re.S | re.I)))
        if imgs and len(text.strip()) < 200:
            out.append(_finding("image_text_only", page, "high", "본문이 이미지 위주(텍스트 200자 미만) → HTML 텍스트 전환 필요"))
        if not _SEMANTIC.search(html):
            out.append(_finding("semantic_missing", page, "medium", "시맨틱 태그(main/section/header 등) 없음"))
        if not re.search(r"<h1\b", html, re.I):
            out.append(_finding("h1_missing", page, "low", "h1 없음"))
        if page == "index.html" and "application/ld+json" not in html:
            out.append(_finding("jsonld_missing", page, "high", "JSON-LD 구조화 데이터 없음", True))
    if "llms.txt" not in files:
        out.append(_finding("llms_txt_missing", "llms.txt", "medium", "llms.txt 없음", True))
    # robots.txt / sitemap.xml: 배포 경로와 호스트 루트 모두 HTTP 200 확인
    root = "{0.scheme}://{0.netloc}/".format(urlsplit(base))
    sub_path = urlsplit(base).path.strip("/") != ""
    for name in ("robots.txt", "sitemap.xml"):
        for scope, b in (("site", base), ("root", root)) if sub_path else (("site", base),):
            url = urljoin(b, name)
            status = http.get(url).status
            if status != 200:
                fixable = scope == "site" and not (name == "robots.txt" and sub_path)
                note = "" if scope == "site" else " (배포 경로 밖 호스트 루트 → 수동 조치 필요)"
                out.append(_finding(f"{name.split('.')[0]}_http_error", name, "high", f"{url} → HTTP {status}{note}", fixable))
    legacy = sorted(f for f in files if re.match(r"new/.*\.php$", f))
    if legacy:
        out.append(_finding("legacy_index_priority", "new/", "high",
                            f"구버전 /new/*.php {len(legacy)}개가 색인 우선될 수 있음 → canonical/301/noindex 수동 조치 필요(보호 경로)"))
    scan = [f for f in profile.get("editable_pages", []) + profile.get("doc_files", []) + profile.get("geo_files", [])
            if f in files]
    for m in (brand_facts or {}).get("mismatches", []):
        located = False
        if m["type"] == "hours":
            for f in scan:
                hits = locate_hours_mismatch(repo.read(f) or "", m["key"], m["canonical_value"])
                if hits:
                    located = True
                    out.append(_finding("site_fact_mismatch", f, "high",
                                        f"{m['type']}.{m['key']} → 정본 '{m['canonical_value']}'({m['canonical_source']}, "
                                        f"{m.get('canonical_fact_id', '')})로 수정 필요. 현재 표기: " + " | ".join(dict.fromkeys(hits))))
        if not located:  # 레포에서 위치를 못 찾으면 출처 단위로라도 남긴다
            for fd in m["found"]:
                out.append(_finding("site_fact_mismatch", fd["source"].removeprefix("repo:"), "high",
                                    f"{m['type']}.{m['key']}: 현재 '{fd['value']}' → 정본 '{m['canonical_value']}'({m['canonical_source']})로 수정 필요"))
    for f in (brand_facts or {}).get("facts", []):
        if f.get("conflict"):
            out.append(_finding("fact_conflict", "brand_facts.json", "high", f"{f['fact_id']} {f['type']}.{f['key']}: {f.get('conflict_note', '')}"))
    return out


def _fact(facts: list[dict], type_: str, key: str | None = None) -> str | None:
    for f in facts:
        if f["type"] == type_ and not f.get("conflict") and (key is None or f["key"] == key):
            return f["value"]
    return None


def build_initial_fixes(repo, profile: dict, brand_facts: dict, findings: list[dict]) -> dict[str, str]:
    """검증 팩트(conflict 제외)만 사용해 llms.txt / sitemap.xml / robots.txt / JSON-LD를 생성."""
    facts = [f for f in brand_facts.get("facts", []) if not f.get("conflict")]
    base, brand = profile["deploy"]["base_url"], profile["brand"]
    pages = profile.get("editable_pages", [])
    checks = {(f["check"], f["auto_fixable"]) for f in findings}
    out: dict[str, str] = {}
    if ("llms_txt_missing", True) in checks:
        labels = {"hours": "진료시간", "address": "주소", "contact": "연락처", "doctor": "의료진", "treatment": "시술", "product": "제품", "other": "기타"}
        lines = [f"# {brand}", "", f"> {brand} 공식 홈페이지: {base}", "", "## 기본 정보"]
        lines += [f"- {labels[f['type']]}({f['key']}): {f['value']}" for f in facts]
        lines += ["", "## 주요 페이지"] + [f"- [{p}]({urljoin(base, p)})" for p in pages]
        out["llms.txt"] = "\n".join(lines) + "\n"
    if ("sitemap_http_error", True) in checks:
        urls = "".join(f"  <url><loc>{urljoin(base, '' if p == 'index.html' else p)}</loc><lastmod>{date.today()}</lastmod></url>\n" for p in pages)
        out["sitemap.xml"] = f'<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n{urls}</urlset>\n'
    if ("robots_http_error", True) in checks:
        out["robots.txt"] = f"User-agent: *\nAllow: /\n\nSitemap: {urljoin(base, 'sitemap.xml')}\n"
    if ("jsonld_missing", True) in checks:
        html = repo.read("index.html") or ""
        ld = {"@context": "https://schema.org", "@type": "MedicalClinic", "name": brand, "url": base}
        if _fact(facts, "address"):
            ld["address"] = _fact(facts, "address")
        if _fact(facts, "contact", "phone"):
            ld["telephone"] = _fact(facts, "contact", "phone")
        tag = f'<script type="application/ld+json">{json.dumps(ld, ensure_ascii=False)}</script>\n'
        m = re.search(r"</head>", html, re.I)
        if m:
            out["index.html"] = html[: m.start()] + tag + html[m.start():]
    return out
