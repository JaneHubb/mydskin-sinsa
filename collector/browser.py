"""브라우저 실행 공용부(scripts/chatgpt_login.py, collector/gpt_runner.py).

- BROWSER_CHANNEL(기본 "chrome")로 설치된 Google Chrome을 우선 사용한다. Playwright 기본 Chromium(Chrome for Testing)은
  Google 로그인에서 "안전하지 않은 브라우저"로 차단되는 경우가 있다.
- 해당 채널이 없으면(Chrome 미설치 리눅스 서버 등) Playwright 기본 chromium으로 자동 폴백한다.
  BROWSER_CHANNEL=chromium 으로 처음부터 기본 chromium을 쓸 수도 있다.
- 자동화 표시(navigator.webdriver, 'Chrome이 자동화된 테스트 소프트웨어에 의해 제어되고 있습니다' 배너)를 끈다.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path

log = logging.getLogger("geo.collector")

STEALTH_ARGS = ["--disable-blink-features=AutomationControlled"]
IGNORE_DEFAULT_ARGS = ["--enable-automation"]
_DEFAULT_CHANNELS = {"", "chromium", "none", "default"}


def launch_options(headless: bool, **extra) -> dict:
    return {"headless": headless, "args": list(STEALTH_ARGS), "ignore_default_args": list(IGNORE_DEFAULT_ARGS),
            "locale": "ko-KR", "timezone_id": "Asia/Seoul", "viewport": {"width": 1280, "height": 900}, **extra}


def launch_persistent(pw, user_data_dir: str | Path, headless: bool, channel: str | None = None):
    """(context, 실제 사용한 채널) 반환. 채널 실행이 실패하면 기본 chromium으로 1번 폴백한다."""
    channel = (os.getenv("BROWSER_CHANNEL", "chrome") if channel is None else channel).strip()
    opts = launch_options(headless)
    if channel.lower() not in _DEFAULT_CHANNELS:
        try:
            return pw.chromium.launch_persistent_context(str(user_data_dir), channel=channel, **opts), channel
        except Exception as e:  # noqa: BLE001  채널 미설치("is not found") 등
            log.warning("브라우저 채널 '%s' 실행 실패 → 기본 chromium 으로 폴백: %s", channel, str(e).splitlines()[0][:200])
    return pw.chromium.launch_persistent_context(str(user_data_dir), **opts), "chromium"
