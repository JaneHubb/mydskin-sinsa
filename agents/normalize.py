"""팩트 값 비교용 정규화. 표기만 다른 값(10:00–20:00 vs 10–20, 쉼표·공백·구두점)을 같은 값으로 본다."""
from __future__ import annotations

import re
import unicodedata

_TIME = re.compile(r"(?<![\d.])(\d{1,2})(?:\s*[:시]\s*(\d{2}))?(?![\d.])")
_TOKEN = re.compile(r"[0-9a-z가-힣]+")
DAY_TOKEN = {"monday": "월", "tuesday": "화", "wednesday": "수", "thursday": "목", "friday": "금",
             "saturday": "토", "sunday": "일", "holiday": "공휴"}


def _base(value: str) -> str:
    return unicodedata.normalize("NFKC", value).lower().replace("®", "").replace("™", "")


def times(value: str) -> tuple[str, ...]:
    """'금 10–20' → ('10:00', '20:00'). 시각으로 볼 수 없는 숫자(25시 이상)는 무시."""
    out = []
    for h, m in _TIME.findall(_base(value)):
        if int(h) <= 24 and int(m or 0) < 60:
            out.append(f"{int(h):02d}:{int(m or 0):02d}")
    return tuple(out)


def canon(type_: str, value: str) -> str:
    v = _base(value)
    if type_ == "hours":
        t = times(v)
        if t:
            return "-".join(t)
        if re.search(r"휴진|휴무", v):
            return "closed"
        if re.search(r"없|않", v):
            return "none"
    return "".join(_TOKEN.findall(v))


def compatible(type_: str, a: str, b: str) -> bool:
    """같은 값이거나, 한쪽이 다른 쪽을 더 자세히 쓴 것(토큰 부분집합)이면 불일치가 아니다."""
    if canon(type_, a) == canon(type_, b):
        return True
    if type_ == "hours":
        return False  # 시간은 정확히 같아야 한다
    ta, tb = set(_TOKEN.findall(_base(a))), set(_TOKEN.findall(_base(b)))
    return bool(ta and tb) and (ta <= tb or tb <= ta)
