#!/usr/bin/env bash
# cron 진입점. 사용: scripts/cron_run.sh <run.py 인자...>   예) scripts/cron_run.sh collect --target re2omyd
# - 패키지가 설치된 python(.venv 또는 conda geo)으로 실행하고 logs/<명령>.log 에 시간과 종료 코드를 남긴다.
# - 같은 명령이 아직 돌고 있으면 이번 회차는 건너뛴다(flock 우선, macOS 등 미지원 시 mkdir 락).
set -uo pipefail
cd "$(dirname "$0")/.."
mkdir -p logs data
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
LOG="logs/$1.log"

if command -v flock >/dev/null 2>&1; then
  exec 9>"data/.lock-$1"
  if ! flock -n 9; then
    echo "[$(date '+%F %T')] 이전 '$1' 실행이 아직 진행 중 → 건너뜀" >> "$LOG"
    exit 0
  fi
else
  LOCKDIR="data/.lock-$1.d"
  if ! mkdir "$LOCKDIR" 2>/dev/null; then
    echo "[$(date '+%F %T')] 이전 '$1' 실행이 아직 진행 중 → 건너뜀" >> "$LOG"
    exit 0
  fi
  trap 'rmdir "$LOCKDIR" 2>/dev/null || true' EXIT
fi

PY=""
for cand in "$HOME/miniconda3/envs/geo/bin/python" "$HOME/anaconda3/envs/geo/bin/python" "$HOME/miniforge3/envs/geo/bin/python" ".venv/bin/python"; do
  if [ -x "$cand" ] && "$cand" -c "import pydantic" >/dev/null 2>&1; then
    PY="$cand"
    break
  fi
done
[ -n "$PY" ] || PY="python3"

{
  echo "=== [$(date '+%F %T')] start: $*"
  "$PY" run.py "$@"
  code=$?
  echo "=== [$(date '+%F %T')] exit $code"
} >> "$LOG" 2>&1
exit "${code:-0}"
