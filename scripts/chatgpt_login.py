"""ChatGPT 1회 로그인(로컬 PC, 화면 있는 환경에서 실행).

브라우저 설치된 Google Chrome(BROWSER_CHANNEL, 기본 chrome)으로 창을 연다(없으면 기본 chromium).
Google 계정으로 로그인할 때 "안전하지 않은 브라우저" 차단을 피하려면 Chrome이 설치된 PC에서 실행한다.
창이 열리면 직접 로그인하고, 터미널에서 Enter를 누르면
  1) 영구 프로필 폴더(CHATGPT_USER_DATA_DIR, 기본 data/chrome_profile)에 로그인이 저장되고
  2) OS와 무관하게 옮길 수 있는 로그인 쿠키 파일(CHATGPT_STORAGE_STATE, 기본 data/chatgpt_state.json)을 만든다.
서버로는 둘 중 하나(권장: 2번 파일)를 복사한다. 두 파일 모두 계정 비밀번호와 같은 수준으로 다룬다.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main() -> None:
    from playwright.sync_api import sync_playwright

    from collector.browser import launch_persistent

    profile = Path(os.getenv("CHATGPT_USER_DATA_DIR", ROOT / "data" / "chrome_profile"))
    state = Path(os.getenv("CHATGPT_STORAGE_STATE", ROOT / "data" / "chatgpt_state.json"))
    selectors = json.loads((ROOT / "config" / "selectors.json").read_text(encoding="utf-8"))
    profile.mkdir(parents=True, exist_ok=True)
    state.parent.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as pw:
        ctx, channel = launch_persistent(pw, profile, headless=False)
        print(f"브라우저: {channel} (BROWSER_CHANNEL 로 변경 가능)")
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(selectors["chat_url"])
        input("열린 창에서 ChatGPT에 로그인한 뒤, 여기서 Enter를 누르세요... ")
        page.goto(selectors["temp_chat_url"])
        page.wait_for_timeout(3000)
        logged_out = any(page.locator(s).count() for s in selectors["logged_out_indicator"])
        ctx.storage_state(path=str(state))
        ctx.close()
    for p in (profile, state.parent):
        p.chmod(0o700)
    state.chmod(0o600)
    print(("⚠ 로그인 버튼이 아직 보입니다. 로그인이 끝났는지 확인하고 다시 실행하세요.\n" if logged_out else "로그인 확인됨.\n")
          + f"프로필: {profile}\n쿠키 파일: {state}")


if __name__ == "__main__":
    main()
