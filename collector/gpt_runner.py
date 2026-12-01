"""ChatGPT 수집기(Playwright, LLM 토큰 0원).

영구 프로필(user_data_dir)로 로그인 유지 + 임시채팅. 2시간 슬롯마다 키워드를 로테이션해
카테고리 1개 단위의 메인 질문 + 후속 질문(최대 2개)을 순차 질의하고 Raw JSON을 저장한다.

셀렉터는 config/selectors.json 의 후보 목록을 순서대로 시도한다. 필수 요소를 끝내 못 찾으면
SelectorError(어느 키, 시도한 후보, URL)를 내고 data/<target>/debug/ 에 스크린샷과 HTML을 남긴다.
"""
from __future__ import annotations

import json
import logging
import random
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .browser import launch_persistent

KST = timezone(timedelta(hours=9))
log = logging.getLogger("geo.collector")


class CollectorError(RuntimeError):
    pass


class LoginRequired(CollectorError):
    pass


class TemporaryChatError(CollectorError):
    pass


class AnswerTimeout(CollectorError):
    pass


class ChallengeBlocked(CollectorError):
    """Cloudflare '사람인지 확인' 페이지에서 멈춤. 자동으로 통과시키지 않는다(사람이 직접 확인)."""


class SelectorError(CollectorError):
    def __init__(self, key: str, tried: list[str], url: str = "", debug: str = ""):
        self.key, self.tried, self.url, self.debug = key, tried, url, debug
        super().__init__(f"셀렉터 '{key}'를 찾지 못했습니다. 시도: {tried} · URL: {url}"
                         + (f" · 디버그 덤프: {debug}" if debug else "")
                         + " → config/selectors.json 의 해당 키에 현재 DOM에 맞는 후보를 추가하세요.")


def clean_url(url: str) -> str:
    """ChatGPT가 붙이는 utm_* 추적 파라미터 제거."""
    u = urlsplit(url)
    q = [(k, v) for k, v in parse_qsl(u.query, keep_blank_values=True) if not k.lower().startswith("utm_")]
    return urlunsplit((u.scheme, u.netloc, u.path, urlencode(q), u.fragment))


def pick_unit(query_sets: list[dict], now: datetime, slot_hours: int = 1) -> dict:
    """슬롯 번호로 결정적 로테이션: 키워드 → (한 바퀴 돌 때마다) 카테고리 → 질문.

    카테고리만 남기고 질문을 비운 초기화 상태(12월 초기 생성 전)에서는 ZeroDivisionError 대신
    무엇을 해야 하는지 담은 QueriesMissing 을 던진다.
    """
    sets = [q for q in query_sets if q.get("categories")]
    slot = int(now.timestamp() // (slot_hours * 3600))
    if not sets:
        raise QueriesMissing("queries.json 에 질문 세트가 없습니다. 먼저 discover 를 실행하세요.")
    qs = sets[slot % len(sets)]
    rnd = slot // len(sets)
    cats = [c for c in qs["categories"] if c.get("queries")]
    if not cats:
        raise QueriesMissing(f"queries.json 에 '{qs.get('keyword')}' 메인 질문이 없습니다"
                             "(카테고리만 남은 초기화 상태). 먼저 discover 를 실행하세요.")
    cat = cats[rnd % len(cats)]
    q = cat["queries"][(rnd // len(cats)) % len(cat["queries"])]
    return {"brand": qs["brand"], "keyword": qs["keyword"], "category": cat["name"],
            "main": q["main"], "followups": q.get("followups", [])[:2], "slot": slot}


class GptRunner:
    def __init__(self, selectors: dict, raw_dir: str | Path, user_data_dir: str | Path = "data/chrome_profile",
                 page_factory=None, sleep=time.sleep, headless: bool = False, storage_state: str | None = None,
                 debug_dir: str | Path | None = None, answer_timeout_s: float = 240, find_timeout_s: float = 15,
                 poll_s: float = 1.0, pause_range_s: tuple[float, float] = (4, 9), require_temporary_chat: bool = True,
                 challenge_wait_s: float | None = None):
        self.s = {k: ([v] if isinstance(v, str) else v) for k, v in selectors.items() if not k.startswith("_")}
        self.raw_dir, self.user_data_dir = Path(raw_dir), Path(user_data_dir)
        self.debug_dir = Path(debug_dir) if debug_dir else self.raw_dir.parent / "debug"
        self.page_factory = page_factory or self._launch
        self.sleep, self.headless, self.storage_state = sleep, headless, storage_state
        self.answer_timeout_s, self.find_timeout_s, self.poll_s = answer_timeout_s, find_timeout_s, poll_s
        self.pause_range_s, self.require_temporary_chat = pause_range_s, require_temporary_chat
        # 확인 페이지 대기: 창이 보이면(headless=0) 사람이 체크할 시간을 주고, headless면 자동 해제만 잠깐 기다린다.
        self.challenge_wait_s = challenge_wait_s if challenge_wait_s is not None else (20 if headless else 180)
        self.used: dict[str, str] = {}  # 키 → 실제로 매칭된 셀렉터(Raw JSON에 기록)
        self.channel: str | None = None  # 실제 사용한 브라우저 채널(chrome / chromium)
        self._pw = self._ctx = None

    # ----- 브라우저 -----
    def _launch(self):
        from playwright.sync_api import sync_playwright  # 지연 import

        self.user_data_dir.mkdir(parents=True, exist_ok=True)
        self._pw = sync_playwright().start()
        self._ctx, self.channel = launch_persistent(self._pw, self.user_data_dir, self.headless)
        log.info("브라우저 채널: %s", self.channel)
        if self.storage_state and Path(self.storage_state).exists():
            # OS가 달라 프로필 쿠키를 복호화하지 못하는 경우를 위해, 내보낸 로그인 쿠키를 주입한다.
            cookies = json.loads(Path(self.storage_state).read_text(encoding="utf-8")).get("cookies", [])
            if cookies:
                self._ctx.add_cookies(cookies)
        return self._ctx.pages[0] if self._ctx.pages else self._ctx.new_page()

    def close(self) -> None:
        if self._ctx:
            if self.storage_state:
                try:  # 갱신된 세션 쿠키를 다시 저장(로그인 수명 연장)
                    self._ctx.storage_state(path=self.storage_state)
                    Path(self.storage_state).chmod(0o600)
                except Exception as e:  # noqa: BLE001
                    log.warning("storage_state 저장 실패: %s", e)
            self._ctx.close()
        if self._pw:
            self._pw.stop()
        self._pw = self._ctx = None

    # ----- 셀렉터 해석 -----
    def _dump(self, page, label: str) -> str:
        try:
            self.debug_dir.mkdir(parents=True, exist_ok=True)
            base = self.debug_dir / f"{datetime.now(KST):%Y%m%dT%H%M%S}_{label}"
            if hasattr(page, "screenshot"):
                page.screenshot(path=str(base) + ".png", full_page=True)
            if hasattr(page, "content"):
                Path(str(base) + ".html").write_text(page.content(), encoding="utf-8")
            return str(base)
        except Exception as e:  # noqa: BLE001
            log.warning("디버그 덤프 실패: %s", e)
            return ""

    def _mark(self, key: str, sel: str) -> None:
        """실제로 쓰인 셀렉터 기록. 1순위가 아니면 처음 바뀔 때 경고."""
        if sel != self.s[key][0] and self.used.get(key) != sel:
            log.warning("셀렉터 폴백 사용: %s → %r (1순위 %r 실패)", key, sel, self.s[key][0])
        self.used[key] = sel

    def _try(self, root, key: str):
        """후보를 순서대로 1회 시도. (locator, selector) 또는 (None, None)."""
        for sel in self.s.get(key, []):
            try:
                loc = root.locator(sel)
                if loc.count():
                    self._mark(key, sel)
                    return loc, sel
            except Exception as e:  # noqa: BLE001  잘못된 셀렉터 문법도 다음 후보로
                log.warning("셀렉터 오류 %s=%r: %s", key, sel, e)
        return None, None

    def _has(self, root, key: str) -> bool:
        """후보 중 하나라도 있는지(기록·경고 없음, 역할 판별용)."""
        for sel in self.s.get(key, []):
            try:
                if root.locator(sel).count():
                    return True
            except Exception:  # noqa: BLE001
                continue
        return False

    def _counts(self, root, key: str) -> dict[str, int]:
        out = {}
        for sel in self.s.get(key, []):
            try:
                out[sel] = root.locator(sel).count()
            except Exception:  # noqa: BLE001
                out[sel] = 0
        return out

    def find(self, root, key: str, page=None, required: bool = True, timeout_s: float | None = None):
        page = page or root
        deadline = timeout_s if timeout_s is not None else self.find_timeout_s
        waited = 0.0
        while True:
            loc, _ = self._try(root, key)
            if loc is not None or waited >= deadline:
                break
            self.sleep(self.poll_s)
            waited += self.poll_s
        if loc is None and required:
            raise SelectorError(key, self.s.get(key, []), getattr(page, "url", ""), self._dump(page, f"missing_{key}"))
        return loc

    def _present(self, root, key: str) -> bool:
        return self._try(root, key)[0] is not None

    # ----- 세션 준비 -----
    def open_temporary_chat(self, page) -> dict:
        try:
            page.goto(self.s["temp_chat_url"][0])
        except Exception as e:  # noqa: BLE001  네트워크 차단·DNS·Cloudflare 등
            raise CollectorError(f"ChatGPT 접속 실패({self.s['temp_chat_url'][0]}): {str(e).splitlines()[0][:200]}") from e
        self.sleep(self.poll_s)
        self._wait_challenge(page)
        if self._present(page, "logged_out_indicator"):
            raise LoginRequired("ChatGPT 로그인이 필요합니다. scripts/chatgpt_login.py 로 다시 로그인한 뒤 "
                                "프로필(또는 storage_state)을 서버로 복사하세요. 덤프: " + self._dump(page, "logged_out"))
        temp = self._temp_active(page)
        if not temp:
            toggle = self.find(page, "temp_chat_toggle", required=False, timeout_s=3)
            if toggle is not None:
                toggle.last.click()
                self.sleep(self.poll_s)
                temp = self._temp_active(page)
        if not temp and self.require_temporary_chat:
            raise TemporaryChatError("임시채팅이 켜졌는지 확인하지 못했습니다(기록이 계정에 남을 수 있어 중단). "
                                     "selectors.json 의 temp_chat_* 후보를 확인하세요. 덤프: " + self._dump(page, "temp_chat"))
        self.find(page, "prompt_input")
        return {"temporary_chat": temp, "url": getattr(page, "url", "")}

    def _wait_challenge(self, page) -> None:
        """Cloudflare 확인 페이지면 사라질 때까지 기다린다(우회·자동 클릭 없음). 끝내 남아 있으면 ChallengeBlocked."""
        if not self._has(page, "challenge_indicator"):
            return
        log.warning("Cloudflare '사람인지 확인' 페이지 감지 → 최대 %.0f초 대기%s", self.challenge_wait_s,
                    "" if self.headless else " (브라우저 창에서 직접 확인을 완료하세요)")
        waited = 0.0
        while waited < self.challenge_wait_s:
            self.sleep(self.poll_s)
            waited += self.poll_s
            if not self._has(page, "challenge_indicator"):
                log.info("확인 페이지 통과(%.0f초)", waited)
                return
        hint = ("CHATGPT_HEADLESS=0 으로 창을 띄워 직접 확인하거나, scripts/chatgpt_login.py 로 다시 로그인하세요"
                if self.headless else "창에서 확인을 완료하지 못했습니다. 잠시 후 다시 실행하세요")
        raise ChallengeBlocked(f"ChatGPT 앞단 Cloudflare 확인 페이지에서 멈췄습니다({self.challenge_wait_s:.0f}초). {hint}. "
                               f"덤프: {self._dump(page, 'challenge')}")

    def _temp_active(self, page) -> bool:
        return self.s["temp_chat_url_marker"][0] in (getattr(page, "url", "") or "") or self._present(page, "temp_chat_active_indicator")

    # ----- 대화 턴 해석 -----
    def _role(self, el) -> str | None:
        """'user' / 'assistant' / None(아직 판별 불가, 예: 응답 생성 직후 빈 턴)."""
        try:
            role = el.get_attribute("data-message-author-role")
        except Exception:  # noqa: BLE001
            role = None
        if role in ("user", "assistant"):
            return role
        # 2026-11 UI: 한 턴 컨테이너(div[data-turn-key])에 질문과 답변이 같이 들어 있어 '메시지 편집'도 함께 있다.
        # 답변 본문 표식이 있으면 (사용자 표식보다 먼저) 어시스턴트 턴으로 본다.
        if self._has(el, "assistant_turn_marker"):
            return "assistant"
        if self._has(el, "user_turn_marker"):          # '메시지 편집' 버튼이 있으면 사용자 턴
            return "user"
        if self._has(el, "answer_done_indicator") or self._has(el, "assistant_body"):
            return "assistant"                          # '메시지 복사'·'소리 내어 읽기' 또는 마크다운 본문
        return None

    def assistant_blocks(self, page) -> tuple[list, int | None, bool]:
        """(어시스턴트 블록 목록, 완료 액션 버튼이 붙은 어시스턴트 턴 수, 턴 컨테이너 기준 여부).
        1) turn 후보로 대화 턴을 찾아 역할을 구분한다(사용자 턴 제외).
        2) 턴 컨테이너를 못 찾으면 assistant_message 후보(본문 블록)에서 사용자 턴을 뺀 것으로 폴백."""
        for sel in self.s.get("turn", []):
            try:
                items = page.locator(sel).all()
            except Exception:  # noqa: BLE001
                continue
            roles = [(t, self._role(t)) for t in items]
            if not any(r for _, r in roles):
                continue  # 이 후보로는 역할 구분 불가 → 다음 후보
            self._mark("turn", sel)
            assistants = [t for t, r in roles if r == "assistant"]
            return assistants, sum(self._done(t) for t in assistants), True
        for sel in self.s.get("assistant_message", []):
            try:
                items = page.locator(sel).all()
            except Exception:  # noqa: BLE001
                continue
            blocks = [b for b in items if self._role(b) != "user"]
            if blocks:
                self._mark("assistant_message", sel)
                return blocks, None, False
        return [], None, False

    def _turn_state(self, turn) -> bool | None:
        """턴 상태 속성(data-talvt-turn-state)이 있으면 완료 여부(True/False), 없으면 None(구 UI)."""
        for sel in self.s.get("turn_state", []):
            try:
                loc = turn.locator(sel)
                if loc.count():
                    attr = sel.strip("[]").split("=")[0]
                    return any((x.get_attribute(attr) or "") == "complete" for x in loc.all())
            except Exception:  # noqa: BLE001
                continue
        return None

    def _done(self, turn) -> bool:
        """턴 완료 여부. 턴 상태 속성이 있으면 그것만 믿는다 — 새 UI는 질문·답변이 한 컨테이너라 사용자 메시지의
        '메시지 복사' 버튼이 답변 생성 중에도 보이기 때문. 없으면 완료 액션 버튼으로 판정."""
        st = self._turn_state(turn)
        return st if st is not None else self._has(turn, "answer_done_indicator")

    def _body(self, block):
        """어시스턴트 블록 안의 본문(마크다운). 못 찾으면 블록 자체."""
        for sel in self.s.get("assistant_body", []):
            try:
                loc = block.locator(sel)
                if loc.count():
                    return loc.last
            except Exception:  # noqa: BLE001
                continue
        return block

    # ----- 한 턴 -----
    def _wait_answer(self, page, n_before: int, done_before: int):
        """완료 판정(먼저 만족하는 것):
        a) 중지 버튼 없음 + 완료 액션 버튼(메시지 복사·소리 내어 읽기) 붙은 어시스턴트 턴 수 증가 + 본문 1회 안정
        b) 중지 버튼 없음 + 본문 3회 연속 안정(완료 버튼을 못 찾는 UI 대비)
        c) 완료 버튼 증가 + 본문 5회 안정(중지 버튼 셀렉터 오탐 대비)
        단, 턴 상태 속성(data-talvt-turn-state, 2026-11 UI)이 있으면 그 값이 'complete' + 본문 1회 안정일 때만 완료."""
        stable, last, waited, state = 0, None, 0.0, {}
        while waited < self.answer_timeout_s:
            blocks, done, _ = self.assistant_blocks(page)
            stop = self._present(page, "stop_button")
            state = {"assistant_blocks": len(blocks), "before": n_before, "done_turns": done,
                     "done_before": done_before, "stop_button": stop, "stable": stable}
            if len(blocks) > n_before:
                text = self._body(blocks[-1]).inner_text()
                stable = stable + 1 if text and text == last else 0
                last = text
                finished = done is not None and done > done_before
                turn_state = self._turn_state(blocks[-1])
                state["turn_state"] = turn_state
                if turn_state is not None:
                    # 새 UI: 상태 속성이 정답. 검색·생각 중 본문이 멈춰 있어도 'complete' 전에는 끝내지 않는다.
                    if text and turn_state and stable >= 1:
                        return blocks[-1]
                elif text and ((not stop and finished and stable >= 1) or (not stop and stable >= 3)
                               or (finished and stable >= 5)):
                    return blocks[-1]
            self.sleep(self.poll_s)
            waited += self.poll_s
        raise AnswerTimeout(f"{self.answer_timeout_s:.0f}초 안에 답변 완료를 감지하지 못했습니다. 상태: {state} · "
                            f"사용 셀렉터: { {k: self.used.get(k) for k in ('turn', 'assistant_message', 'stop_button')} } · "
                            f"덤프: {self._dump(page, 'answer_timeout')}")

    def _links(self, locator, section: str) -> list[dict]:
        out = []
        for a in locator.all():
            href = a.get_attribute("href")
            if href and href.startswith("http"):
                out.append({"url": clean_url(href), "title": (a.inner_text() or "").strip(), "section": section})
        return out

    def _sources_button(self, page, turn, by_turn: bool, before: dict[str, int]):
        """이번 답변의 출처 버튼. 턴 컨테이너가 있으면 그 턴 안에서만 찾고, 없으면 질문 전보다 개수가 늘어난
        후보만 인정한다(이전 턴의 출처 버튼을 잘못 누르지 않도록). 없으면 None."""
        if by_turn:
            return self.find(turn, "sources_button", page=page, required=False, timeout_s=2)
        for sel, n in self._counts(page, "sources_button").items():
            if n > before.get(sel, 0):
                self._mark("sources_button", sel)
                return page.locator(sel)
        return None

    def _ask(self, page, question: str, is_followup: bool) -> dict:
        blocks, done, _ = self.assistant_blocks(page)
        n_before, done_before = len(blocks), done or 0
        src_before = self._counts(page, "sources_button")
        box = self.find(page, "prompt_input")
        box.fill(question)
        send = self.find(page, "send_button", required=False, timeout_s=3)
        if send is not None:
            send.last.click()
        else:  # 전송 버튼을 못 찾으면 Enter로 전송
            log.warning("send_button 미발견 → Enter 키로 전송")
            box.press("Enter")
        self._wait_answer(page, n_before, done_before)
        blocks, _, by_turn = self.assistant_blocks(page)
        turn = blocks[-1]
        body = self._body(turn)
        result = {"question": question, "is_followup": is_followup, "answer_text": body.inner_text(),
                  "answer_html": body.inner_html(), "sources": [], "sources_panel_text": "", "sources_panel_html": "",
                  "suggested_followups": []}
        inline, _ = self._try(body, "inline_citation_link")
        if inline is not None:
            result["sources"] += self._links(inline, "inline")
        # 출처 패널: 이번 턴에 출처 버튼이 있을 때만 연다. 일반 답변(버튼 없음)은 sources=[] 로 정상 저장.
        btn = self._sources_button(page, turn, by_turn, src_before)
        if btn is None:
            log.info("이번 답변에 출처 버튼 없음 → sources 는 본문 링크만(%d개)", len(result["sources"]))
        else:
            btn.last.click()
            panel = self.find(page, "sources_panel", required=False, timeout_s=5)
            if panel is None:
                log.warning("출처 버튼은 눌렀지만 패널을 찾지 못함: %s", self._dump(page, "sources_panel"))
            else:
                result["sources_panel_text"] = panel.inner_text()
                result["sources_panel_html"] = panel.inner_html()
                think_sec, _ = self._try(panel, "sources_thinking_section")
                thinking = []
                if think_sec is not None:
                    links, _ = self._try(think_sec, "sources_link")
                    thinking = self._links(links, "thinking") if links is not None else []
                t_urls = {t["url"] for t in thinking}
                links, _ = self._try(panel, "sources_link")
                cited = [l for l in (self._links(links, "citation") if links is not None else []) if l["url"] not in t_urls]
                result["sources"] += cited + thinking
                close = self.find(page, "sources_close", required=False, timeout_s=1)
                if close is not None:
                    close.last.click()
        uniq: dict[str, dict] = {}
        for src in result["sources"]:  # 같은 URL은 패널(citation/thinking) 정보를 우선
            if src["url"] not in uniq or uniq[src["url"]]["section"] == "inline":
                uniq[src["url"]] = src
        result["sources"] = list(uniq.values())
        chips, _ = self._try(page, "followup_chip")
        result["suggested_followups"] = [c.inner_text().strip() for c in chips.all()] if chips is not None else []
        return result

    # ----- 한 단위(메인 + 후속) -----
    def run_unit(self, unit: dict, now: datetime | None = None) -> Path:
        now = now or datetime.now(KST)
        page = self.page_factory()
        try:
            session = self.open_temporary_chat(page)
            turns = []
            for i, q in enumerate([unit["main"]] + unit.get("followups", [])[:2]):
                if i:
                    self.sleep(random.uniform(*self.pause_range_s))
                turns.append(self._ask(page, q, is_followup=i > 0))
        finally:
            self.close()
        slug = re.sub(r"[^0-9A-Za-z가-힣]+", "-", f"{unit['keyword']}-{unit['category']}").strip("-")
        run_id = f"{now.strftime('%Y%m%dT%H%M%S')}_{slug}"
        raw = {"run_id": run_id, "ts": now.isoformat(timespec="seconds"), "brand": unit["brand"],
               "keyword": unit["keyword"], "category": unit["category"], "temporary_chat": session["temporary_chat"],
               "selectors_used": dict(self.used), "browser_channel": self.channel, "turns": turns}
        out = self.raw_dir / now.strftime("%Y-%m-%d") / f"{run_id}.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
        return out


def preflight(runner: GptRunner) -> dict:
    """질문 없이 로그인·임시채팅·입력창만 점검하고 스크린샷을 남긴다(서버 설치 직후 확인용)."""
    page = runner.page_factory()
    try:
        report = {"ok": False, "url": "", "title": ""}
        try:
            report.update(runner.open_temporary_chat(page))
            report["ok"] = True
        except CollectorError as e:
            report["error"] = f"{type(e).__name__}: {e}"
        report["url"] = getattr(page, "url", "")
        report["title"] = page.title() if hasattr(page, "title") else ""
        report["selectors_used"] = dict(runner.used)
        report["browser_channel"] = runner.channel
        report["screenshot"] = runner._dump(page, "preflight") + ".png"
        return report
    finally:
        runner.close()


class QueriesMissing(CollectorError):
    pass


def collect_once(*, config_dir: str | Path, data_dir: str | Path, runner: GptRunner, now: datetime | None = None,
                 keyword: str | None = None, brand: dict | None = None) -> list[dict]:
    """스케줄러 진입점: (키워드의) 질문 로테이션 → 질의 → 파싱/적재.

    brand: {"brand", "brand_aliases", "alias_all_of", "brand_domains"}. 없으면 config_dir/site_profile.json 사용
    (온보딩 전·소스 레포 미연결 사이트도 targets.json 값으로 수집할 수 있게).
    """
    from . import parser

    config_dir, data_dir = Path(config_dir), Path(data_dir)
    if brand is None:
        p = json.loads((config_dir / "site_profile.json").read_text(encoding="utf-8"))
        brand = {"brand": p["brand"], "brand_aliases": p["brand_aliases"], "alias_all_of": p.get("alias_all_of", []),
                 "brand_domains": p.get("brand_domains") or [p["homepage_url"]]}
    qpath = config_dir / "queries.json"
    if not qpath.exists():
        raise QueriesMissing(f"{qpath} 가 없습니다. 먼저 discover 를 실행하세요.")
    query_sets = json.loads(qpath.read_text(encoding="utf-8"))
    if keyword is not None:
        query_sets = [q for q in query_sets if q["keyword"].casefold() == keyword.casefold()]
        if not query_sets:
            raise QueriesMissing(f"{qpath} 에 키워드 '{keyword}' 질문 세트가 없습니다(이전 키워드로 만든 파일). "
                                 f"discover 를 다시 실행하세요.")
    now = now or datetime.now(KST)
    unit = pick_unit(query_sets, now)
    unit["brand"] = brand["brand"]
    raw_path = runner.run_unit(unit, now)
    matcher = parser.BrandMatcher(brand["brand_aliases"], brand.get("alias_all_of"))
    return parser.ingest(raw_path, data_dir / "geo.db", data_dir / "parsed", matcher, brand["brand_domains"])
