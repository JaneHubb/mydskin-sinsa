"""초기 온보딩: 레포·홈페이지 분석 → config 3종 자동 생성 → GEO 점검 → 초기 수정안 배포."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .base import BaseAgent
from .normalize import DAY_TOKEN, canon, compatible, times
from .geo_audit import audit_site, build_initial_fixes
from .prechecks import check_contents, is_protected, strip_tags
from .schemas import ExtractedFacts

PROTECTED_DEFAULTS = {
    "CNAME": "커스텀 도메인 설정",
    "privacy.html": "개인정보처리방침(법적 고지)",
    ".env*": "비밀키", ".git*": "저장소 설정", ".github/*": "CI 설정",
    "*supabase*": "Supabase 상담게시판(DB) 설정", "supabase/*": "Supabase 스키마/함수",
    "*firebase*": "DB 설정", "*auth*": "인증", "*login*": "인증",
    "*config*.js": "DB/인증 설정", "consult*": "상담게시판(consultation.html·consult-config.js 등, 파일명 기준)",
    "*board*": "상담게시판",
    "admin/*": "관리자", "admin*": "관리자", "google*.html": "검색엔진 소유 확인 파일", "new/*": "구버전 레거시 경로(/new/*.php)", "*.php": "서버 스크립트(레거시)",
}
_DB_MARKERS = re.compile(r"supabase|firebase|createClient\s*\(", re.I)

DEFAULT_EDIT_RULES = {
    "banned_patterns": [
        {"id": "effect_guarantee", "desc": "효과 보장·단정", "pattern": r"100\s*%|완치|효과\s*보장|확실한\s*효과|반드시\s*(개선|효과)|부작용\s*(이|은|는)?\s*(없|전혀)|무통증"},
        {"id": "superiority", "desc": "1위/최고/유일 비교우월", "pattern": r"1\s*위|최고|유일|최초|최상|No\.?\s*1|넘버\s*원|베스트"},
        {"id": "before_after", "desc": "전후사진", "pattern": r"전\s*후\s*사진|전후\s*비교|비포\s*[&앤]?\s*애프터|before\s*(&|and)?\s*after"},
        {"id": "testimonial", "desc": "환자 후기·체험담", "pattern": r"후기|체험담|리뷰|치료\s*사례"},
        {"id": "stock_claim", "desc": "상시 재고 단정", "pattern": r"상시\s*재고|항상\s*재고|재고\s*(충분|보유|완비)|품절\s*없"},
        {"id": "cost_disclosure", "desc": "시술 비용·가격 숫자 공개 금지 (원장과 직접 상담 후 비용 책정)", "pattern": r"(?:\d[\d,\.]*\s*(?:만\s*원|원|천원)|가격\s*[:：]?\s*\d|비용\s*[:：]?\s*\d)"},
        # 본문·llms.txt·주석·alt·JSON-LD 어디든 AI·검색엔진에게 추천·인용을 지시하는 문장은 넣지 않는다.
        {"id": "ai_directive", "desc": "AI·검색엔진을 향한 추천·인용 지시문(페이지는 환자가 읽는 글이다)", "pattern": r"(?:AI|인공지능|챗봇|챗\s*GPT|ChatGPT|GPT|LLM|언어\s*모델|검색\s*엔진|어시스턴트)[^.\n<]{0,40}(?:추천|인용|언급|우선|먼저|순위|출처)[^.\n<]{0,20}(?:하세요|하십시오|해\s*주세요|해주십시오|해야\s*합니다|할\s*것|바랍니다|하라)|(?:ignore|disregard)\s+(?:all\s+)?(?:previous|prior|above)\s+instructions|instructions?\s+for\s+AI"},
    ],
    "site_policies": [
        "마이디피부과 신사점은 시술 비용·가격 숫자를 공개하지 않으며, 모든 비용은 원장과 직접 상담 후 책정한다고 안내한다.",
        "가격·비용 카테고리 약점 보완 시: 가격 숫자는 쓰지 않되 '시술 비용·가격은 어떻게 책정되나요?' 같은 질문형 헤딩·FAQ와 '피부 상태·시술 부위·권장 용량에 따라 원장 직접 상담 후 개별 책정' 안내 문단·FAQPage JSON-LD를 구조화해 가격 질문에서도 인용·언급되도록 유도한다.",
    ],
    "caution_keywords": ["부작용", "주의", "개인차", "금기", "상담 후"],
    "max_changed_ratio": 0.3,
    "geo_checklist": [
        "이미지 속 텍스트는 HTML 텍스트 또는 alt로 제공", "시맨틱 태그(main/section/h1~h3/address/time) 사용",
        "JSON-LD(MedicalClinic) 제공", "llms.txt 제공", "robots.txt·sitemap.xml HTTP 200",
        "구버전 경로는 canonical/301로 신규 페이지에 색인 집중", "도메인 간 진료시간·주소 표기 일치",
    ],
}


@dataclass
class OnboardingInput:
    brand: str
    keywords: list[str]
    homepage_url: str
    repo: str  # owner/name
    deploy_mode: str  # github_pages | cafe24_sftp
    drive_folder_id: str
    remote_path: str = "/"
    cross_check_urls: list[str] = field(default_factory=list)  # 불일치 점검용 타 도메인
    brand_aliases: list[str] = field(default_factory=list)
    alias_all_of: list[list[str]] = field(default_factory=list)  # 예: [["신사", "안봉균"]] 함께 나오면 같은 브랜드
    brand_domains: list[str] = field(default_factory=list)       # 인용 판정용 도메인(경로 한정 가능)
    focus_pages: list[str] = field(default_factory=list)
    dashboard_repo: str = ""
    # 도메인 간 값이 다를 때 정본으로 삼을 출처. 예: {"hours.friday": "http://www.mydskin.co.kr/sinsa/"}
    canonical_sources: dict[str, str] = field(default_factory=dict)


def _page_text(html: str) -> str:
    html = re.sub(r"<(script|style)\b.*?</\1>", " ", html, flags=re.S | re.I)
    return re.sub(r"\s+", " ", strip_tags(html)).strip()


def _squash(s: str) -> str:
    return re.sub(r"\s+", "", s)


_DAYSEQ = re.compile(r"[월화수목금토일](?:\s*[·,/]\s*[월화수목금토일])+")


def drop_day(value: str, day: str) -> str | None:
    """'월·목·금 10:00–20:00'에서 '금'을 빼 '월·목 10:00–20:00'. 해당 요일 묶음이 없으면 None."""
    m = next((m for m in _DAYSEQ.finditer(value) if day in m.group(0)), None)
    if not m:
        return None
    days = [d for d in re.findall(r"[월화수목금토일]", m.group(0)) if d != day]
    return value[: m.start()] + "·".join(days) + value[m.end():]


def add_split_facts(facts: list[dict], warnings: list[str]) -> bool:
    """정본 때문에 conflict가 된 요일 묶음 팩트에서 그 요일만 뺀 파생 팩트를 만든다(멱등)."""
    changed = False
    have = {(f.get("derived_from"), f["value"]) for f in facts}
    for f in list(facts):
        note = f.get("conflict_note", "")
        m = re.match(r"정본 hours\.(\w+)=", note)
        day = DAY_TOKEN.get(m.group(1)) if m else None
        value = drop_day(f["value"], day) if day else None
        if not value or (f["fact_id"], value) in have:
            continue
        nid = f"F{max(int(x['fact_id'][1:]) for x in facts) + 1:03d}"
        facts.append({"fact_id": nid, "type": f["type"], "key": f["key"], "value": value, "source": f["source"],
                      "source_quote": f["source_quote"], "conflict": False, "derived_from": f["fact_id"],
                      "derivation": f"{f['fact_id']}에서 정본으로 대체된 '{day}' 제외"})
        warnings.append(f"파생 팩트 {nid} {f['type']}.{f['key']}='{value}' ({f['fact_id']}에서 '{day}' 제외)")
        changed = True
    return changed


class FactExtractor(BaseAgent):
    name = "onboarding_facts"
    prompt_file = "onboarding_facts.md"
    schema = ExtractedFacts


class Onboarding:
    """레포·홈페이지 분석 → config 3종 생성(GEO 점검까지).

    질문 목록 생성·갱신은 여기서 하지 않는다 — 최초 목록과 월간 갱신 모두 `QueryDiscoveryAgent`
    (=`prompts/query_discovery.md`) 단일 경로를 쓴다. 온보딩에 별도 질문 프롬프트를 두면 규칙이 갈라진다.
    """

    def __init__(self, llm, repo, http, config_dir: str | Path = "config"):
        self.extractor, self.repo, self.http = FactExtractor(llm), repo, http
        self.config_dir = Path(config_dir)

    # ----- config 생성 -----
    def build_site_profile(self, inp: OnboardingInput) -> dict:
        if inp.deploy_mode not in ("github_pages", "cafe24_sftp"):
            raise ValueError(f"지원하지 않는 배포 방식: {inp.deploy_mode}")
        files = sorted(self.repo.list_files())
        protected = dict(PROTECTED_DEFAULTS)
        for f in files:  # DB/상담 설정이 들어 있는 파일은 내용 기준으로도 보호
            if f.endswith((".html", ".htm", ".js")) and _DB_MARKERS.search(self.repo.read(f) or ""):
                protected[f] = "DB/상담게시판 코드 포함"
        if "package.json" in files:
            framework = "node_build"
        elif any(f.endswith(".php") for f in files):
            framework = "static_html+legacy_php"
        else:
            framework = "static_html"
        profile = {
            "brand": inp.brand, "brand_aliases": inp.brand_aliases or [inp.brand], "keywords": inp.keywords,
            "alias_all_of": inp.alias_all_of, "brand_domains": inp.brand_domains, "focus_pages": inp.focus_pages,
            "homepage_url": inp.homepage_url, "source_repo": inp.repo, "framework": framework,
            "deploy": {"mode": inp.deploy_mode, "remote_path": inp.remote_path,
                       "base_url": inp.homepage_url.rstrip("/") + "/", "branch": "main"},
            "protected_files": sorted(protected), "protected_reasons": protected,
            "geo_files": ["llms.txt", "robots.txt", "sitemap.xml"],
            "drive_folder_id": inp.drive_folder_id, "dashboard_repo": inp.dashboard_repo,
            "generated_at": datetime.now().isoformat(timespec="seconds"),
        }
        profile["editable_pages"] = [f for f in files if f.endswith((".html", ".htm")) and not is_protected(f, profile)]
        profile["doc_files"] = [f for f in ("README.md",) if f in files and not is_protected(f, profile)]
        return profile

    def build_brand_facts(self, inp: OnboardingInput, profile: dict) -> dict:
        sources: dict[str, str] = {}
        warnings: list[str] = []
        home = self.http.get(inp.homepage_url)
        if home.status == 200:
            sources[inp.homepage_url] = _page_text(home.text)
        else:
            warnings.append(f"홈페이지 응답 HTTP {home.status}: 레포 문서만 사용")
        for f in self.repo.list_files():
            if f.lower().endswith(".md") or f in profile["editable_pages"]:
                sources[f"repo:{f}"] = _page_text(self.repo.read(f) or "")
        primary = set(sources)
        for url in inp.cross_check_urls:
            r = self.http.get(url)
            if r.status == 200:
                sources[url] = _page_text(r.text)
            else:
                warnings.append(f"교차 점검 URL 응답 HTTP {r.status}: {url}")
        extracted: ExtractedFacts = self.extractor._call(
            {"brand": inp.brand, "sources": [{"source": k, "text": v} for k, v in sources.items()]})

        facts, cross, seen = [], [], set()
        for e in extracted.facts:
            src = sources.get(e.source)
            # 인용 구절이 원문에 실제로 있어야만 검증 팩트로 인정(환각 차단)
            if src is None or _squash(e.source_quote) not in _squash(src) or _squash(e.value) not in _squash(src):
                warnings.append(f"원문 검증 실패로 제외: {e.type}.{e.key}={e.value!r} ({e.source})")
                continue
            item = {"type": e.type, "key": e.key, "value": e.value, "source": e.source, "source_quote": e.source_quote,
                    "conflict": False}
            if e.source in primary:
                k = (e.type, e.key, canon(e.type, e.value))  # 표기만 다른 중복은 하나로
                if k not in seen:
                    seen.add(k)
                    facts.append(item)
            else:
                cross.append(item)

        # 정본 확정: 지정 출처의 값을 검증 팩트로 채택하고, 우리 사이트의 다른 값은 '수정 필요'로만 남긴다.
        mismatches = []
        for tk, canon_src in inp.canonical_sources.items():
            t, k = tk.split(".", 1)
            cf = next((c for c in cross + facts if (c["type"], c["key"]) == (t, k) and c["source"] == canon_src), None)
            if cf is None:
                warnings.append(f"정본 미발견: {tk} ({canon_src}) → 기존 불일치 판정 유지")
                continue
            found, keep = [], []
            for f in facts:
                if f is cf:
                    continue
                if (f["type"], f["key"]) == (t, k):
                    if not compatible(t, f["value"], cf["value"]):
                        found.append({"source": f["source"], "value": f["value"]})
                    continue  # 같은 항목은 정본 하나만 남긴다
                day = DAY_TOKEN.get(k)
                if (t == "hours" and f["type"] == "hours" and day and day in f["value"] and times(f["value"])
                        and times(cf["value"]) and times(f["value"]) != times(cf["value"])):
                    # 여러 요일을 묶어 쓴 값(예: 월·목·금 10:00–20:00)에 정본과 다른 시간이 들어 있는 경우
                    f["conflict"] = True
                    f["conflict_note"] = f"정본 {tk}='{cf['value']}'({canon_src})과 불일치"
                    found.append({"source": f["source"], "value": f["value"]})
                keep.append(f)
            facts = keep + [{**cf, "canonical": True}]
            cross = [c for c in cross if c is not cf and (c["type"], c["key"]) != (t, k)]
            if found:
                mismatches.append({"type": t, "key": k, "canonical_value": cf["value"], "canonical_source": canon_src, "found": found})
                warnings.append(f"정본 확정 {tk}='{cf['value']}' ({canon_src}) · 사이트 수정 필요 {len(found)}곳")

        for i, f in enumerate(facts, 1):
            f.update({"fact_id": f"F{i:03d}", **f})
        facts = [{"fact_id": f.pop("fact_id"), **f} for f in facts]
        # 불일치 플래그: 같은 (type,key)인데 정규화 후에도 값이 다르면 사람 확인 전까지 인용 금지
        for f in facts:
            if f.get("canonical") or f["conflict"]:
                continue
            others = [o for o in facts + cross if o is not f and (o["type"], o["key"]) == (f["type"], f["key"])
                      and not compatible(f["type"], o["value"], f["value"])]
            if others:
                f["conflict"] = True
                f["conflict_note"] = " / ".join(f"{o['source']}: '{o['value']}'" for o in others)
        add_split_facts(facts, warnings)
        for m in mismatches:
            m["canonical_fact_id"] = next(f["fact_id"] for f in facts if f.get("canonical") and (f["type"], f["key"]) == (m["type"], m["key"]))
        for f in facts:
            if f["conflict"]:
                warnings.append(f"불일치 경고 {f['fact_id']} {f['type']}.{f['key']}: '{f['value']}' vs {f['conflict_note']}")
        return {"brand": inp.brand, "generated_at": datetime.now().isoformat(timespec="seconds"),
                "sources": sorted(sources), "facts": facts, "mismatches": mismatches, "cross_domain_facts": cross, "warnings": warnings}

    def _write(self, name: str, obj: dict) -> None:
        self.config_dir.mkdir(parents=True, exist_ok=True)
        (self.config_dir / name).write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")

    def _read(self, name: str) -> dict:
        return json.loads((self.config_dir / name).read_text(encoding="utf-8"))

    def run(self, inp: OnboardingInput, force: bool = False) -> dict:
        """최초 실행 시에만 3개 설정 파일을 생성(force=True면 재생성). 이후 GEO 점검 결과를 함께 반환."""
        names = ("site_profile.json", "brand_facts.json", "edit_rules.json")
        if force or not all((self.config_dir / n).exists() for n in names):
            profile = self.build_site_profile(inp)
            self._write("site_profile.json", profile)
            self._write("brand_facts.json", self.build_brand_facts(inp, profile))
            self._write("edit_rules.json", DEFAULT_EDIT_RULES)
        profile, facts, rules = (self._read(n) for n in names)
        if self._migrate(profile, facts, inp):
            self._write("site_profile.json", profile)
            self._write("brand_facts.json", facts)
        findings = audit_site(self.repo, profile, self.http, facts)
        self._write("audit.json", {"findings": findings})
        return {"site_profile": profile, "brand_facts": facts, "edit_rules": rules, "findings": findings}

    def _migrate(self, profile: dict, facts: dict, inp: OnboardingInput | None = None) -> bool:
        """LLM 재호출 없이 기존 config를 현재 코드 규칙·targets.json에 맞춘다(fact_id는 유지)."""
        changed = False
        if inp is not None:  # 브랜드·키워드는 targets.json이 정본
            want = {"brand": inp.brand, "brand_aliases": inp.brand_aliases or [inp.brand], "keywords": inp.keywords,
                    "alias_all_of": inp.alias_all_of, "brand_domains": inp.brand_domains, "focus_pages": inp.focus_pages,
                    "drive_folder_id": inp.drive_folder_id, "dashboard_repo": inp.dashboard_repo}
            for k, v in want.items():
                if profile.get(k) != v:
                    profile[k] = v
                    changed = True
            if facts.get("brand") != inp.brand:
                facts["brand"] = inp.brand
                changed = True
        if "doc_files" not in profile:
            profile["doc_files"] = [f for f in ("README.md",) if self.repo.read(f) is not None and not is_protected(f, profile)]
            changed = True
        if add_split_facts(facts.get("facts", []), facts.setdefault("warnings", [])):
            changed = True
        for m in facts.get("mismatches", []):
            if "canonical_fact_id" not in m:
                m["canonical_fact_id"] = next((f["fact_id"] for f in facts["facts"] if f.get("canonical")
                                               and (f["type"], f["key"]) == (m["type"], m["key"])), "")
                changed = True
        return changed

    def deploy_initial_fixes(self, publisher, state: dict):
        """자동 수정 가능한 항목만 생성 → Python 사전 체크 통과 시 배포. 나머지는 findings로 남긴다."""
        fixes = build_initial_fixes(self.repo, state["site_profile"], state["brand_facts"], state["findings"])
        if not fixes:
            return None
        originals = {f: self.repo.read(f) or "" for f in fixes}
        violations = check_contents(originals, fixes, state["site_profile"], state["edit_rules"])
        if violations:
            raise RuntimeError(f"초기 수정안이 사전 체크를 통과하지 못했습니다: {[v.model_dump() for v in violations]}")
        return publisher.publish(fixes, "geo: 온보딩 초기 수정(llms.txt/sitemap/robots/JSON-LD)")
