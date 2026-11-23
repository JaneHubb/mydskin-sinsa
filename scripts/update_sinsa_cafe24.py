"""Update Cafe24 /www/sinsa/ hours (Fri 10:00-20:00, holiday phone check) & Kakao ID."""
from __future__ import annotations

import ftplib
import io
import os
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from run import _load_env  # noqa: E402

REPLACEMENTS = [
    (
        "<div><dt>금요일</dt><dd>10:00–21:00</dd></div>",
        "<div><dt>금요일</dt><dd>10:00–20:00</dd></div>",
    ),
    (
        "<div><dt>일요일·공휴일</dt><dd>휴진</dd></div>",
        "<div><dt>일요일</dt><dd>휴진</dd></div><div><dt>공휴일</dt><dd>진료 · 시간 전화 확인</dd></div>",
    ),
    (
        "문의 02-3444-8585</p>",
        "문의 02-3444-8585 · 카카오톡 ID: myd34448585 (마이디피부과(신사점))</p>",
    ),
    (
        "02-3444-8585</a></p></div>",
        "02-3444-8585</a> · 카카오톡 ID: myd34448585</p></div>",
    ),
    (
        "월·목 10:00–20:00<br/>수 14:00–20:00<br/>금 10:00–21:00<br/>토 09:30–15:00<br/>화·일·공휴일 휴진",
        "월·목·금 10:00–20:00<br/>수 14:00–20:00<br/>토 09:30–15:00<br/>화·일 휴진 · 공휴일 전화 확인",
    ),
]


def main() -> None:
    _load_env(ROOT / ".env")
    host = os.environ["CAFE24_HOST"]
    user = os.environ["CAFE24_USER"]
    pw = os.environ["CAFE24_PASSWORD"]
    port = int(os.getenv("CAFE24_PORT", "21"))
    use_tls = os.getenv("CAFE24_FTP_TLS", "0") == "1"

    ftp = ftplib.FTP_TLS() if use_tls else ftplib.FTP()
    ftp.connect(host, port, timeout=30)
    ftp.login(user, pw)
    if use_tls:
        ftp.prot_p()

    backup_dir = ROOT / "cafe24_backup" / "sinsa"
    backup_dir.mkdir(parents=True, exist_ok=True)

    try:
        for fn in ("index.html", "skin-botox.html"):
            buf = io.BytesIO()
            ftp.retrbinary(f"RETR www/sinsa/{fn}", buf.write)
            orig = buf.getvalue().decode("utf-8")
            (backup_dir / fn).write_text(orig, encoding="utf-8")

            updated = orig
            for old, new in REPLACEMENTS:
                updated = updated.replace(old, new)

            if updated == orig:
                print(f"SKIP (already updated or pattern missing): {fn}")
                continue

            ftp.storbinary(f"STOR www/sinsa/{fn}", io.BytesIO(updated.encode("utf-8")))
            print(f"UPLOADED: www/sinsa/{fn}")
    finally:
        ftp.quit()

    with urllib.request.urlopen("http://www.mydskin.co.kr/sinsa/index.html", timeout=15) as resp:
        live = resp.read().decode("utf-8", "replace")
    print(
        "LIVE CHECK:",
        "금10-20=" + str("<div><dt>금요일</dt><dd>10:00–20:00</dd></div>" in live),
        "공휴일전화=" + str("진료 · 시간 전화 확인" in live),
        "카톡=" + str("myd34448585" in live),
    )


if __name__ == "__main__":
    main()
