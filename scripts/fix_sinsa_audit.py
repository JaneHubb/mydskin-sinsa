"""sinsa:index.html JSON-LD 및 sinsa:llms.txt 자동 생성·업로드 + sinsa/audit.json 갱신.

사이트 문서의 표준 도메인은 `http://www.mydskin.co.kr/sinsa/` 이다.
(`https://mydcompany.cafe24.com` 은 같은 서버의 임시 도메인 — 여기서 다시 쓰지 않는다.)
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from run import _load_env  # noqa: E402

JSON_LD = {
    "@context": "https://schema.org",
    "@type": "MedicalClinic",
    "name": "마이디피부과의원 신사점",
    "alternateName": ["마이디피부과 신사점", "MYD 피부과 신사점"],
    "url": "http://www.mydskin.co.kr/sinsa/",
    "telephone": "+82-2-3444-8585",
    "medicalSpecialty": "Dermatology",
    "address": {
        "@type": "PostalAddress",
        "streetAddress": "강남대로 605, 휴먼타워 5층",
        "addressLocality": "서초구",
        "addressRegion": "서울특별시",
        "addressCountry": "KR",
    },
    "openingHoursSpecification": [
        {"@type": "OpeningHoursSpecification", "dayOfWeek": ["Monday", "Thursday", "Friday"], "opens": "10:00", "closes": "20:00"},
        {"@type": "OpeningHoursSpecification", "dayOfWeek": "Wednesday", "opens": "14:00", "closes": "20:00"},
        {"@type": "OpeningHoursSpecification", "dayOfWeek": "Saturday", "opens": "09:30", "closes": "15:00"},
    ],
    "sameAs": [
        "https://re2omyd.com/",
        "https://blog.naver.com/mydskin",
        "https://www.youtube.com/@Re2OBBA",
        "https://www.instagram.com/wilbedoc",
        "https://www.threads.net/@wilbedoc",
    ],
}

LLMS_TXT = """# 마이디피부과의원 신사점 (MYD Dermatology Clinic Sinsa)

> 서울 서초구 강남대로 605 휴먼타워 5층(신사역 4번 출구 인근)에 위치한 피부과 전문의 안봉균 대표원장 진료 피부과입니다.

## 주요 페이지
- [신사점 메인 안내](http://www.mydskin.co.kr/sinsa/index.html): 의료진, 진료과목, 오시는 길, 진료시간
- [스킨보톡스 안내](http://www.mydskin.co.kr/sinsa/skin-botox.html): 스킨보톡스 시술 개념, 일반 보톡스와의 차이, 주의사항 FAQ
- [신사점 소식·자료실](http://www.mydskin.co.kr/sinsa/news.html): 최신 진료 안내 및 시술 정보
- [리투오(Re2O) 공식 안내](https://re2omyd.com/re2o.html): ECM 기반 스킨부스터 리투오 안내

## 진료시간 및 문의
- 월·목·금: 10:00–20:00 (점심시간 별도 없음)
- 수요일: 14:00–20:00
- 토요일: 09:30–15:00
- 화요일·일요일: 휴진
- 공휴일: 진료·시간 전화 확인
- 전화: 02-3444-8585 / 카카오톡 ID: myd34448585
"""


def main() -> None:
    _load_env(ROOT / ".env")
    import paramiko

    host = os.environ["CAFE24_HOST"]
    port = int(os.environ.get("CAFE24_PORT", "3822"))
    user = os.environ["CAFE24_USER"]
    pw = os.environ["CAFE24_PASSWORD"]
    remote_dir = os.environ.get("CAFE24_REMOTE_DIR", "www/sinsa").strip("/")

    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    ssh.connect(host, port=port, username=user, password=pw, timeout=20)
    try:
        sftp = ssh.open_sftp()
        idx_path = f"{remote_dir}/index.html"
        with sftp.open(idx_path, "r") as f:
            html = f.read().decode("utf-8")
        if "application/ld+json" not in html and "</head>" in html:
            ld_tag = f'<script type="application/ld+json">\n{json.dumps(JSON_LD, ensure_ascii=False, indent=2)}\n</script>\n</head>'
            html = html.replace("</head>", ld_tag, 1)
            with sftp.open(idx_path, "w") as f:
                f.write(html)
            print(f"Updated {idx_path} with JSON-LD")
        else:
            print(f"Skipped {idx_path} (already has JSON-LD)")

        llms_path = f"{remote_dir}/llms.txt"
        with sftp.open(llms_path, "w") as f:
            f.write(LLMS_TXT)
        print(f"Uploaded {llms_path} ({len(LLMS_TXT)} chars)")
    finally:
        ssh.close()

    audit_path = ROOT / "config" / "sites" / "skin-botox" / "audit.json"
    if audit_path.exists():
        audit = json.loads(audit_path.read_text(encoding="utf-8"))
        audit["findings"] = [
            f for f in audit.get("findings", [])
            if not ((f.get("file") == "index.html" and f.get("check") == "json_ld")
                    or (f.get("file") == "llms.txt" and f.get("check") == "llms_txt"))
        ]
        audit_path.write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Updated {audit_path}: remaining findings={len(audit['findings'])}")


if __name__ == "__main__":
    main()
