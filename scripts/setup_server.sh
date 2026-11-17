#!/usr/bin/env bash
# 학교 리눅스 서버 설치 스크립트(재실행해도 안전). 사용: bash scripts/setup_server.sh
#   SKIP_PLAYWRIGHT_INSTALL=1  브라우저 다운로드 생략(이미 설치된 경우)
#   INSTALL_ANTHROPIC=1        논문 대량 실험용 anthropic SDK도 설치
#   INSTALL_CRON=1             아래 출력되는 crontab 항목을 실제로 등록(기존 항목은 유지)
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT="$(pwd)"
PY="${PYTHON:-python3}"
say() { printf '\n\033[1m== %s\033[0m\n' "$*"; }

say "1. Python 확인"
"$PY" -c 'import sys; assert sys.version_info >= (3, 10), sys.version; print(sys.version.split()[0])' \
  || { echo "Python 3.10 이상이 필요합니다. PYTHON=/경로/python3.11 bash scripts/setup_server.sh 처럼 지정하세요."; exit 1; }

say "2. 가상환경(.venv) + 패키지"
[ -d .venv ] || "$PY" -m venv .venv
.venv/bin/pip install -q --upgrade pip
EXTRAS="collector,deploy,drive,dev"; [ "${INSTALL_ANTHROPIC:-0}" = 1 ] && EXTRAS="$EXTRAS,llm"
.venv/bin/pip install -q -e ".[${EXTRAS}]"
echo "설치 완료: [${EXTRAS}]"

say "3. Playwright Chromium"
if [ "${SKIP_PLAYWRIGHT_INSTALL:-0}" = 1 ]; then
  echo "건너뜀(SKIP_PLAYWRIGHT_INSTALL=1)"
else
  .venv/bin/python -m playwright install chromium
  if .venv/bin/python - <<'PY'
from playwright.sync_api import sync_playwright
with sync_playwright() as p:
    b = p.chromium.launch(headless=True); b.close()
PY
  then echo "Chromium 실행 확인"
  else
    echo "⚠ Chromium 실행 실패: 시스템 라이브러리가 부족합니다. 관리자에게 다음 실행을 요청하세요:"
    echo "   sudo $ROOT/.venv/bin/python -m playwright install-deps chromium"
  fi
fi

say "4. 디렉터리·비밀 파일 권한"
mkdir -p data logs reports
chmod 700 data logs
[ -d data/chrome_profile ] && chmod 700 data/chrome_profile
[ -f data/chatgpt_state.json ] && chmod 600 data/chatgpt_state.json
if [ ! -f .env ]; then cp .env.example .env; echo ".env 생성(.env.example 복사) → 값을 채우세요"; fi
chmod 600 .env
ls -ld data logs .env

say "5. Claude CLI(주간 사이클용)"
if command -v "${CLAUDE_CLI_PATH:-claude}" >/dev/null 2>&1; then
  echo "claude: $(command -v "${CLAUDE_CLI_PATH:-claude}")  → cron에서 못 찾으면 .env 의 CLAUDE_CLI_PATH 에 이 절대 경로를 넣으세요"
else
  echo "⚠ claude 없음. 주간 사이클(weekly)을 돌리려면: npm install -g @anthropic-ai/claude-code 후 'claude' 실행해 로그인"
fi

say "6. 스모크 테스트(외부 연동 전부 mock)"
.venv/bin/python -m pytest -q tests/test_smoke.py

say "7. crontab 항목"
CRON=$(cat <<CRONEOF
# rejuvinol-geo (서버 시간대 기준: $(date +%Z))
0 */2 * * *  $ROOT/scripts/cron_run.sh collect --target re2omyd
30 23 * * *  $ROOT/scripts/cron_run.sh daily --target re2omyd
0 9 * * 1    $ROOT/scripts/cron_run.sh weekly --target re2omyd --dry-run
CRONEOF
)
echo "$CRON"
if [ "${INSTALL_CRON:-0}" = 1 ]; then
  ( crontab -l 2>/dev/null | grep -v 'rejuvinol-geo\|scripts/cron_run.sh' ; echo "$CRON" ) | crontab -
  echo "→ crontab 등록 완료 (crontab -l 로 확인)"
else
  echo "→ 등록하려면: INSTALL_CRON=1 bash scripts/setup_server.sh  또는 crontab -e 에 붙여넣기"
fi

say "완료. 다음: .env 채우기 → 로그인 쿠키 복사 → '.venv/bin/python run.py collect --target re2omyd --preflight'"
