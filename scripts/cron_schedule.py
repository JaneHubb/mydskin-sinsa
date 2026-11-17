"""KST 기준 일정을 서버 시간대의 crontab 줄로 변환한다(setup_server.sh 에서 사용).

- collect: 매시 정각. 단 weekly 가 도는 '수요일 03시(KST)' 1슬롯은 비운다.
- weekly : 수요일 03:00 KST (승인 전 --dry-run)
- daily  : 매일 23:30 KST
사용: python3 scripts/cron_schedule.py <프로젝트 절대경로> [--weekly-live]
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))


def _local(dow_mon0: int, hour: int, minute: int) -> tuple[int, int, int]:
    """KST(월=0 요일, 시, 분) → 서버 로컬(cron 요일 0=일, 시, 분)."""
    base = datetime(2026, 11, 16, tzinfo=KST)  # 월요일
    t = (base + timedelta(days=dow_mon0, hours=hour, minutes=minute)).astimezone()
    return (t.weekday() + 1) % 7, t.hour, t.minute


def _ranges(nums: list[int]) -> str:
    out, i = [], 0
    while i < len(nums):
        j = i
        while j + 1 < len(nums) and nums[j + 1] == nums[j] + 1:
            j += 1
        out.append(str(nums[i]) if i == j else f"{nums[i]}-{nums[j]}")
        i = j + 1
    return ",".join(out)


def lines(root: str, weekly_live: bool = False) -> list[str]:
    w_dow, w_h, w_m = _local(2, 3, 0)      # 수요일 03:00 KST
    _, d_h, d_m = _local(0, 23, 30)        # 매일 23:30 KST
    other_days = _ranges([d for d in range(7) if d != w_dow])
    other_hours = _ranges([h for h in range(24) if h != w_h])
    run = f"{root}/scripts/cron_run.sh"
    tz = datetime.now().astimezone().strftime("%Z(UTC%z)")
    return [
        f"# rejuvenor-geo · 서버 시간대 {tz} 기준으로 변환됨 (KST: collect 매시, 수 03시 제외 / weekly 수 03:00 / daily 23:30)",
        f"0 * * * {other_days}  {run} collect",
        f"0 {other_hours} * * {w_dow}  {run} collect",
        f"{w_m} {w_h} * * {w_dow}  {run} weekly --target re2omyd{'' if weekly_live else ' --dry-run'}",
        f"{d_m} {d_h} * * *  {run} daily",
    ]


if __name__ == "__main__":
    print("\n".join(lines(sys.argv[1].rstrip("/"), "--weekly-live" in sys.argv)))
