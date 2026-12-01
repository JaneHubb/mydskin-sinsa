"""월간 질문 갱신 규칙과 이력(`queries.history.json`).

제인 님이 확정한 규칙을 코드로 고정한다(LLM 제안 → 여기서 판정).

- **카테고리 고정**: 기존 카테고리 이름·순서를 그대로 두고 그 안의 질문만 갱신한다.
- **같은 의도면 문구 유지(keep)**: 기존 질문을 그대로 쓴다. 문구가 바뀌면 대시보드 시계열 비교가 끊긴다.
- **추가(add)**: ① 이번 달 급상승, ② 웹 트렌드/후속 질문에 2개월 연속 등장, ③ GPT 후속 질문 30일 내 5회 이상.
- **제거(remove)**: 웹 트렌드와 후속 질문 양쪽에서 **2개월 연속** 사라졌을 때만. `manual_queries.json` 은 절대 제거하지 않는다.

이력 파일은 질문·주제마다 `first_seen` / `last_seen` / `months_seen` / `months_missing_in_trends` 를 남겨
다음 달 실행이 2개월 규칙을 판정할 수 있게 한다.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

KST = timezone(timedelta(hours=9))

HISTORY_FILE = "queries.history.json"
ADD_MIN_FOLLOWUP_COUNT = 5   # GPT 후속 질문 30일 내 등장 횟수 기준
REMOVE_MONTHS = 2            # 트렌드·후속 질문 양쪽에서 사라져야 하는 연속 개월
KEEP_SIMILARITY = 0.55       # 문장이 달라도 같은 의도로 볼 최소 유사도
TOPIC_SIMILARITY = 0.55      # 주제 문자열이 달라도 같은 주제로 볼 최소 유사도


# ---------------------------------------------------------------- 문자열·월 유틸
def norm_text(text: str) -> str:
    """비교용 정규화: 소문자 + 공백·문장부호 제거(한글·영숫자만)."""
    return re.sub(r"[^0-9a-z가-힣]+", "", (text or "").lower())


def _bigrams(text: str) -> set[str]:
    s = norm_text(text)
    if len(s) < 2:
        return {s} if s else set()
    return {s[i:i + 2] for i in range(len(s) - 1)}


def similarity(a: str, b: str) -> float:
    """문장 유사도(문자 2-gram Jaccard). 한국어 어미 변화에 강하고 결정적이다."""
    x, y = _bigrams(a), _bigrams(b)
    if not x or not y:
        return 0.0
    return round(len(x & y) / len(x | y), 4)


_PARTICLES = ("으로서", "으로써", "에서는", "에게서", "이라고", "이라는", "에서도", "으로는", "한테서", "부터",
              "까지", "에서", "으로", "라는", "이라도", "이나", "거나", "이랑", "한테", "보다", "처럼", "라고",
              "라도", "은", "는", "이", "가", "을", "를", "에", "의", "도", "와", "과", "랑", "로", "야",
              "요", "해", "돼", "만")


def tokens(text: str) -> set[str]:
    """비교용 토큰(단어). 조사만 떼어 낸다: '운동은'→'운동'."""
    out = set()
    for w in re.findall(r"[0-9a-z가-힣]+", (text or "").lower()):
        for p in _PARTICLES:
            if w.endswith(p) and len(w) - len(p) >= 2:
                w = w[: -len(p)]
                break
        out.add(w)
    return out


def overlap(a: str, b: str) -> float:
    """포함 비율(짧은 쪽 기준). 짧은 주제 문구가 긴 질문 안에 들어있는지 볼 때 쓴다."""
    A, B = tokens(a), tokens(b)
    if not A or not B:
        return 0.0
    if min(len(A), len(B)) < 2:  # 한 단어짜리 주제는 문자 유사도로만
        return similarity(a, b)
    return round(len(A & B) / min(len(A), len(B)), 4)


def topicmatch(a: str, b: str) -> float:
    """주제·질문 매칭 점수: 단어 포함 비율과 문자 유사도 중 큰 값(짧은 주제가 긴 질문에 덮이는지)."""
    return max(overlap(a, b), similarity(a, b))


def same_topic(a: str, b: str) -> float:
    """주제·주제 동일성 점수(단어 Jaccard와 문자 유사도 중 큰 값).

    '리투오 화장 시점' 과 '리투오 운동 시점' 처럼 수식어만 같고 소재가 다른 주제를
    같은 주제로 뭉개지 않도록, 질문↔주제(포함 비율)보다 엄격하게 판정한다.
    """
    if norm_text(a) == norm_text(b):
        return 1.0
    x, y = tokens(a), tokens(b)
    if not x or not y:
        return 0.0
    return max(round(len(x & y) / len(x | y), 4), similarity(a, b))


def month_str(dt: datetime | None = None) -> str:
    return (dt or datetime.now(KST)).astimezone(KST).strftime("%Y-%m")


def prev_month(month: str) -> str:
    y, m = (int(v) for v in month.split("-"))
    return f"{y - 1}-12" if m == 1 else f"{y}-{m - 1:02d}"


def consecutive_months(months: list[str] | None, month: str, n: int = 2) -> int:
    """`month` 부터 거꾸로 몇 개월이 연속으로 들어 있는지."""
    seen, cur, k = set(months or []), month, 0
    for _ in range(n):
        if cur not in seen:
            break
        k, cur = k + 1, prev_month(cur)
    return k


# ---------------------------------------------------------------- 이력 읽기·쓰기
def load_history(path: str | Path) -> dict:
    p = Path(path)
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_history(path: str | Path, history: dict) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(history, ensure_ascii=False, indent=2), encoding="utf-8")
    return p


def missing_streak(entry: dict | None, month: str) -> int:
    """그 질문/주제가 지금까지 연속 몇 개월 관찰되지 않았는지(이번 달 포함).

    같은 달에 두 번 돌려도(수동 재실행) 한 달치만 센다.
    """
    e = entry or {}
    prev = int(e.get("months_missing_in_trends") or 0)
    return prev if e.get("last_checked_month") == month else prev + 1


def history_payload(entry: dict, month: str, max_topics: int = 40, max_questions: int = 60) -> dict:
    """에이전트에게 넘길 압축 이력. 같은 주제·질문 문자열을 그대로 재사용하게 해 2개월 판정을 정확히 한다."""
    topics = [{"topic": t.get("topic", k), "category": t.get("category", ""),
               "months_seen": t.get("months_seen", []),
               "months_missing_in_trends": t.get("months_missing_in_trends", 0)}
              for k, t in (entry.get("topics") or {}).items()]
    questions = [{"main": q.get("main", ""), "category": q.get("category", ""),
                  "first_seen": q.get("first_seen", ""), "last_seen": q.get("last_seen", ""),
                  "months_missing_in_trends": q.get("months_missing_in_trends", 0)}
                 for q in (entry.get("questions") or {}).values()]
    topics.sort(key=lambda t: (-consecutive_months(t["months_seen"], month), -len(t["months_seen"]), t["topic"]))
    return {"months": entry.get("months", []), "month": month, "prev_month": prev_month(month),
            "topics": topics[:max_topics], "questions": questions[:max_questions],
            "remove_rule_months": REMOVE_MONTHS}


# ---------------------------------------------------------------- 판정 규칙
def _category_for(name: str, names: list[str]) -> str | None:
    """제안 카테고리 → 기존 카테고리 이름. 기존 체계에 없으면 None(새 카테고리)."""
    if not names:
        return name
    n = norm_text(name)
    for nm in names:
        if norm_text(nm) == n:
            return nm
    best = max(names, key=lambda nm: similarity(name, nm))
    return best if similarity(name, best) >= 0.3 else None


def _match_existing(question: str, ref: str, pool: list[dict]) -> dict | None:
    """기존 질문 중 같은 의도(=같은 질문) 찾기: ① 에이전트가 지목한 문장 ② 정확히 같은 문장 ③ 유사도."""
    for q in pool:
        if ref and norm_text(ref) == norm_text(q["main"]):
            return q
    for q in pool:
        if norm_text(question) == norm_text(q["main"]):
            return q
    best = max(pool, key=lambda q: similarity(question, q["main"]), default=None)
    if best is not None and similarity(question, best["main"]) >= KEEP_SIMILARITY:
        return best
    return None


def _topic_entry(hist: dict, topic: str) -> dict | None:
    topics = hist.get("topics") or {}
    key = norm_text(topic)
    if key in topics:
        return topics[key]
    best = max(topics.values(), key=lambda t: same_topic(topic, t.get("topic", "")), default=None)
    if best is not None and same_topic(topic, best.get("topic", "")) >= 0.6:
        return best
    return None


def add_reason(question: str, *, observed: list[dict], hist: dict, suggested: list[dict], month: str) -> str | None:
    """추가가 허용되는 이유(없으면 None = 추가하지 않는다)."""
    for t in observed:
        if topicmatch(question, t.get("topic", "")) >= TOPIC_SIMILARITY and t.get("momentum") == "surging":
            return f"이번 달 급상승 주제('{t.get('topic')}')"
    for t in observed:
        if topicmatch(question, t.get("topic", "")) < TOPIC_SIMILARITY:
            continue
        entry = _topic_entry(hist, t.get("topic", "")) or {}
        months = list(dict.fromkeys([*entry.get("months_seen", []), month]))  # 이번 달 관찰 포함
        if consecutive_months(months, month, REMOVE_MONTHS) >= REMOVE_MONTHS:
            return f"웹 트렌드·후속 질문에 {REMOVE_MONTHS}개월 연속 등장('{t.get('topic')}')"
    for s in suggested:
        if int(s.get("count") or 0) >= ADD_MIN_FOLLOWUP_COUNT and topicmatch(question, s.get("question", "")) >= 0.5:
            return f"GPT 후속 질문 30일 내 {s['count']}회 등장"
    return None


def remove_reason(entry: dict | None, *, month: str) -> str | None:
    """제거가 허용되는 이유(없으면 None = 유지)."""
    streak = missing_streak(entry, month)
    if streak >= REMOVE_MONTHS:
        return f"웹 트렌드·GPT 후속 질문 양쪽에서 {streak}개월 연속 사라짐"
    return None


def _normalize_items(items) -> list[dict]:
    """manual_queries.json 항목(문자열 또는 {main, followups})을 질문 dict로."""
    out = []
    for it in items or []:
        if isinstance(it, str):
            q = {"main": it.strip(), "followups": []}
        elif isinstance(it, dict):
            q = {"main": str(it.get("main", "")).strip(), "followups": [str(f).strip() for f in (it.get("followups") or []) if str(f).strip()]}
        else:
            continue
        if q["main"]:
            out.append(q)
    return out


def reconcile(*, existing: list[dict], proposal: list[dict], manual: dict, hist: dict, suggested: list[dict],
              observed: list[dict], month: str) -> tuple[list[dict], list[dict], list[str]]:
    """LLM 제안에 2개월 규칙을 적용해 최종 카테고리·변경 내역을 만든다.

    existing  : 이번 키워드의 기존 카테고리 [{"name", "queries":[{"main","followups"}]}]
    proposal  : 에이전트 제안 [{"name", "queries":[{"main","followups","existing_ref"}]}]
    manual    : manual_queries.json 의 이 키워드 항목 {"카테고리": [질문, ...]}
    hist      : 이 키워드의 이력 항목(topics/questions)
    suggested : top_suggested_followups() 결과
    observed  : 이번 달 관찰 주제(ObservedTopic dump)
    반환      : (카테고리, 변경 내역, 사람이 읽을 주의사항)
    """
    names = [c["name"] for c in existing]
    pool = [{"category": c["name"], **q} for c in existing for q in c.get("queries", [])]
    first_run = not pool
    hist_questions = hist.get("questions") or {}

    kept: dict[int, dict] = {}      # pool index → 질문
    changes: list[dict] = []
    notes: list[str] = []
    matched_idx: set[int] = set()
    proposed: set[str] = set()

    for cat in proposal:
        target = _category_for(cat.get("name", ""), names)
        if target is None and names:
            notes.append(f"새 카테고리 제안 '{cat.get('name')}' 는 기존 카테고리 체계 유지 규칙에 따라 무시했습니다.")
        for q in cat.get("queries", []):
            main = (q.get("main") or "").strip()
            if not main or norm_text(main) in proposed:
                continue
            proposed.add(norm_text(main))
            hit = _match_existing(main, q.get("existing_ref", ""), [p for i, p in enumerate(pool) if i not in matched_idx])
            if hit is not None:
                idx = next(i for i, p in enumerate(pool) if p is hit)
                matched_idx.add(idx)
                kept[idx] = hit
                reason = "같은 의도의 기존 질문이라 문구를 그대로 유지"
                if norm_text(main) != norm_text(hit["main"]):
                    reason += f" (제안 문장 '{main}' → 기존 문장 유지)"
                changes.append({"action": "keep", "category": hit["category"], "question": hit["main"], "reason": reason})
                continue
            # 새 질문 후보
            if first_run:
                reason = "최초 질문 목록 생성"
            else:
                reason = add_reason(main, observed=observed, hist=hist, suggested=suggested, month=month)
            if not reason:
                notes.append(f"제안 질문 '{main}' 은 추가 조건(급상승·2개월 연속·후속 5회)을 충족하지 않아 넣지 않았습니다.")
                continue
            if target is None:
                if names:  # 기존 카테고리 체계가 있으면 그 안에만 넣는다(새 카테고리 금지)
                    notes.append(f"제안 질문 '{main}' 이 기존 카테고리에 속하지 않아 넣지 않았습니다.")
                    continue
                target = cat.get("name", "")
            if target not in names:
                names.append(target)
            followups = [str(f).strip() for f in (q.get("followups") or []) if str(f).strip()][:2]
            kept[len(pool)] = {"category": target, "main": main, "followups": followups}
            pool.append({"category": target, "main": main, "followups": followups})
            matched_idx.add(len(pool) - 1)
            changes.append({"action": "add", "category": target, "question": main, "reason": reason})

    # 기존 질문 중 제안에 없던 것: 수동 등록 / 2개월 연속 소멸 여부로 유지·제거
    for i, q in enumerate(pool):
        if i in matched_idx:
            continue
        entry = hist_questions.get(norm_text(q["main"])) or next(
            (v for v in hist_questions.values() if norm_text(v.get("main", "")) == norm_text(q["main"])), None)
        reason = remove_reason(entry, month=month)
        if reason is None:
            kept[i] = q
            changes.append({"action": "keep", "category": q["category"], "question": q["main"],
                            "reason": f"아직 {missing_streak(entry, month)}개월만 사라져 유지(제거는 {REMOVE_MONTHS}개월 연속 필요)"})
        else:
            changes.append({"action": "remove", "category": q["category"], "question": q["main"], "reason": reason})

    # manual_queries.json: 카테고리·질문을 항상 유지(제거 금지)
    seen = {norm_text(q["main"]) for q in kept.values()}
    for cat_name, items in (manual or {}).items():
        target = cat_name if (not names or cat_name in names) else (_category_for(cat_name, names) or cat_name)
        for q in _normalize_items(items):
            if norm_text(q["main"]) in seen:
                continue
            kept[len(pool)] = {"category": target, "main": q["main"], "followups": q["followups"][:2]}
            pool.append({"category": target, "main": q["main"], "followups": q["followups"][:2]})
            seen.add(norm_text(q["main"]))
            if target not in names:
                names.append(target)
            changes.append({"action": "keep", "category": target, "question": q["main"],
                            "reason": "수동 등록 질문(manual_queries.json)은 항상 유지"})

    categories = [{"name": n, "queries": []} for n in names]
    by_name = {c["name"]: c for c in categories}
    for i in sorted(kept):  # 기존 순서 → 새 질문 순서 유지
        q = kept[i]
        cat = by_name.get(q["category"]) or by_name.setdefault(q["category"], {"name": q["category"], "queries": []})
        if cat not in categories:
            categories.append(cat)
        cat["queries"].append({"main": q["main"], "followups": list(q.get("followups") or [])})
    # 카테고리는 고정: 질문이 모두 빠져도 카테고리 이름은 남긴다(다음 달 같은 자리에 쌓기 위해).
    return categories, changes, notes


# ---------------------------------------------------------------- 이력 갱신
def update_history(entry: dict, *, month: str, observed: list[dict], final_questions: list[dict],
                   proposed: list[str] | None = None, now: datetime | None = None) -> dict:
    """이번 달 관찰 주제와 최종 질문 목록으로 이력을 갱신한다(2개월 규칙의 근거).

    질문의 `months_missing_in_trends` 는 "이번 달 트렌드·후속 질문에서 관찰되었는지"로만 샌다.
    관찰 = 에이전트가 다시 제안한 질문(`proposed`, 기존 질문을 문구 그대로 재사용한 경우 포함)이거나
    이번 달 관찰 주제(`observed`)에 덮인 질문. 목록에 남았다는 사실만으로는 초기화되지 않는다
    (2개월 연속 사라짐을 세려면 실제 관찰 여부로만 판정해야 한다).
    """
    entry.setdefault("topics", {})
    entry.setdefault("questions", {})
    months = entry.setdefault("months", [])
    if month not in months:
        months.append(month)
    entry["updated_at"] = (now or datetime.now(KST)).astimezone(KST).isoformat(timespec="seconds")

    for t in observed:
        topic = (t.get("topic") or "").strip()
        if not topic:
            continue
        key = norm_text(topic)
        e = entry["topics"].setdefault(key, {"topic": topic, "first_seen": month})
        e.setdefault("months_seen", [])
        if month not in e["months_seen"]:
            e["months_seen"].append(month)
        e.update(topic=topic, last_seen=month, months_missing_in_trends=0, last_checked_month=month,
                 category=t.get("category") or e.get("category", ""),
                 seen_in=list(dict.fromkeys(list(e.get("seen_in", [])) + list(t.get("seen_in") or []))),
                 momentum=t.get("momentum") or "steady")

    for e in entry["topics"].values():  # 이번 달 보이지 않은 주제
        if e.get("last_checked_month") != month:
            e["months_missing_in_trends"] = int(e.get("months_missing_in_trends") or 0) + 1
            e["last_checked_month"] = month

    finals = {norm_text(q["main"]): q for q in final_questions}
    known = set(finals) | set(entry["questions"])
    mains = {k: (finals.get(k) or entry["questions"][k]).get("main", "") for k in known}
    observed_keys = {norm_text(t) for t in (proposed or [])}
    for t in observed:  # 관찰 주제가 덮는 질문도 관찰된 것으로 본다
        for k, main in mains.items():
            if main and topicmatch(t.get("topic", ""), main) >= TOPIC_SIMILARITY:
                observed_keys.add(k)
    for key in known:
        e = entry["questions"].setdefault(key, {"main": mains.get(key, ""), "first_seen": month})
        if key in finals:
            e.update(main=finals[key]["main"], category=finals[key].get("category", e.get("category", "")))
        if key in observed_keys:
            e.update(last_seen=month, months_missing_in_trends=0, last_checked_month=month)
        elif e.get("last_checked_month") != month:
            e["months_missing_in_trends"] = int(e.get("months_missing_in_trends") or 0) + 1
            e["last_checked_month"] = month
    return entry


# ---------------------------------------------------------------- 사람이 읽는 리포트
def _fmt_change(c: dict) -> str:
    return f"- **[{c['category']}]** {c['question']} — {c['reason']}"


def render_report(*, brand: str, keyword: str, month: str, categories: list[dict], changes: list[dict],
                  checked_sources: list[dict], observed: list[dict], suggested: list[dict], hist: dict, notes: list[str],
                  searches: list[str] | None = None, followup_top: list[dict] | None = None) -> str:
    """월간 질문 탐색 리포트(Markdown 본문). 비전문가가 10초 안에 이번 달 변경을 알 수 있게 쓴다."""
    kept = [c for c in changes if c["action"] == "keep"]
    added = [c for c in changes if c["action"] == "add"]
    removed = [c for c in changes if c["action"] == "remove"]
    total = sum(len(c["queries"]) for c in categories)
    lines = [
        f"# 질문 탐색 리포트 — {brand} ({keyword}) · {month}",
        "",
        f"- **결과**: 메인 질문 {total}개 (유지 {len(kept)} · 추가 {len(added)} · 제거 {len(removed)})",
        f"- **확인한 출처**: {len(checked_sources)}곳" + (f" · 웹 검색 {len(searches)}회" if searches else ""),
        f"- **이번 달 관찰 주제**: {len(observed)}개",
        "",
        "## 1. 카테고리별 현황",
        "",
        "| 카테고리 | 메인 질문 | 유지 | 추가 | 제거 |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    for cat in categories:
        cat_kept = [c for c in kept if c["category"] == cat["name"]]
        cat_add = [c for c in added if c["category"] == cat["name"]]
        cat_rm = [c for c in removed if c["category"] == cat["name"]]
        lines.append(f"| {cat['name']} | {len(cat['queries'])} | {len(cat_kept)} | {len(cat_add)} | {len(cat_rm)} |")

    lines += ["", "## 2. 이번 달 결정"]
    if not changes:
        lines.append("- 변경 없음")
    else:
        if added:
            lines += ["", "### 추가", *[_fmt_change(c) for c in added]]
        if removed:
            lines += ["", "### 제거", *[_fmt_change(c) for c in removed]]
        if kept:
            lines += ["", "### 유지", *[_fmt_change(c) for c in kept]]
    if notes:
        lines += ["", "### 참고", *[f"- {n}" for n in notes]]

    lines += ["", "## 3. 이번 달 관찰 주제 (2개월 판정 누적)", ""]
    if not observed:
        lines.append("- 관찰된 주제 없음")
    for t in observed:
        streak = consecutive_months((hist.get("topics", {}).get(norm_text(t.get("topic", ""))) or {}).get("months_seen", []), month)
        where = ", ".join({"web_trend": "웹 트렌드", "suggested_followups": "GPT 후속 질문"}.get(s, s) for s in (t.get("seen_in") or [])) or "-"
        lines.append(f"- {t.get('topic')} ({t.get('category') or '-'}) — {where} · {t.get('momentum', 'steady')} · 누적 {streak}개월")

    lines += ["", "## 4. 확인한 출처 (실제로 열어본 페이지)", ""]
    if not checked_sources:
        lines.append("- 기록된 출처 없음")
    for s in checked_sources:
        name = f"**{s.get('site_name')}** " if s.get("site_name") else ""
        lines.append(f"- {name}{s.get('url')} — {s.get('summary') or '요약 없음'}")

    lines += ["", "## 5. GPT 후속 질문 빈도 (최근 30일)", ""]
    top = followup_top if followup_top is not None else suggested
    if not top:
        lines.append("- geo.db 수집 데이터 없음(이번 달은 후속 질문 입력 없이 진행)")
    else:
        lines += ["| 후속 질문 | 횟수 | 테스트 횟수 | 키워드 · 카테고리 |", "| --- | ---: | ---: | --- |"]
        for s in top[:15]:
            lines.append(f"| {s.get('question')} | {s.get('count')} | {s.get('sessions', '-')} | {s.get('keyword', '')} {s.get('category', '')} |")
    return "\n".join(lines) + "\n"


def write_report(path: str | Path, **kwargs) -> Path:
    """render_report 본문을 파일로 저장한다(기존 호출부·테스트 호환)."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(render_report(**kwargs), encoding="utf-8")
    return p
