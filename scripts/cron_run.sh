#!/usr/bin/env bash
# cron 진입점. 사용: scripts/cron_run.sh <run.py 인자...>   예) scripts/cron_run.sh collect --target re2omyd
# - 프로젝트 venv의 python으로 실행하고 logs/<명령>.log 에 시간과 종료 코드를 남긴다.
# - 같은 명령이 아직 돌고 있으면(flock) 이번 회차는 건너뛴다.
set -uo pipefail
cd "$(dirname "$0")/.."
mkdir -p logs data
LOG="logs/$1.log"
exec 9>"data/.lock-$1"
if ! flock -n 9; then
  echo "[$(date '+%F %T')] 이전 '$1' 실행이 아직 진행 중 → 건너뜀" >> "$LOG"
  exit 0
fi
PY=".venv/bin/python"; [ -x "$PY" ] || PY="python3"
{
  echo "=== [$(date '+%F %T')] start: $*"
  "$PY" run.py "$@"
  code=$?
  echo "=== [$(date '+%F %T')] exit $code"
} >> "$LOG" 2>&1
exit "${code:-0}"
