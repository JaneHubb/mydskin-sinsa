"""SQLite → 정적 1페이지 대시보드(Chart.js, 로그인 불필요)."""
from __future__ import annotations

import json
import random
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

from collector import storage
from collector.gpt_runner import KST

TEMPLATE = Path(__file__).parent / "template.html"


def _sample_conn(brand: str, days: int = 14) -> sqlite3.Connection:
    """수집 데이터가 아직 없을 때 화면 확인용 예시(메모리 DB, 실제 DB에는 쓰지 않음)."""
    conn = storage.connect(":memory:")
    rnd = random.Random(7)
    cats = ["정보 탐색", "비교·선택", "가격·비용", "부작용·주의", "병원 추천"]
    rows = []
    for d in range(days):
        ts = (datetime.now(KST) - timedelta(days=days - 1 - d)).replace(hour=10).isoformat(timespec="seconds")
        for i in range(6):
            rec = rnd.random() < 0.06 + d * 0.012  # 턴 확률(세션 단위 비율이 현실적인 범위가 되도록)
            rows.append({"run_id": f"sample{d}-{i // 3}", "turn_index": i % 3, "ts": ts, "day": ts[:10], "brand": brand,
                         "keyword": ("re2o", "스킨보톡스")[i // 3], "category": cats[(d + i // 3) % len(cats)], "question": "(샘플) 예시 질문",
                         "is_followup": int(i % 3 != 0), "cited": int(rnd.random() < 0.03 + d * 0.01),
                         "cited_in_thinking": 0, "mentioned": int(rec or rnd.random() < 0.1), "recommended": int(rec),
                         "rank": rnd.choice([1, 2, 3]) if rec else None,
                         "competitors": rnd.sample(["경쟁 A", "경쟁 B", "경쟁 C", "경쟁 D", "경쟁 E"], 2),
                         "source_domains": [], "suggested_followups": [], "raw_path": ""})
    storage.insert_rows(conn, rows)
    return conn


def _normalize_context(context: dict | None) -> dict:
    """화면이 항상 같은 키를 보도록 비어 있는 섹션을 채운다(구버전 호출부·context 없이 빌드할 때)."""
    ctx = dict(context or {})
    for key, empty in (("discover", []), ("cycles", []), ("latest_by_site", []), ("findings", []), ("queries", [])):
        ctx.setdefault(key, empty)
    return ctx


def build_dashboard(db_path: str | Path | list, out_path: str | Path = "reports/dashboard/index.html", brand: str = "",
                    days: int = 30, context: dict | None = None, sample: bool = False) -> str:
    """db_path: 한 개 또는 여러 개(같은 브랜드의 사이트별 수집 DB를 합쳐 한 화면으로)."""
    since = (datetime.now(KST) - timedelta(days=days)).strftime("%Y-%m-%d")
    rows = []
    for p in (db_path if isinstance(db_path, list) else [db_path]):
        if not Path(p).exists():
            continue  # 아직 수집 전인 사이트
        conn = storage.connect(p)
        try:
            rows += storage.load_rows(conn, since)
        finally:
            conn.close()
    data = storage.dashboard_data_from_rows(rows)
    is_sample = False
    if sample and data["overall"]["n"] == 0:
        conn = _sample_conn(brand)
        try:
            data, is_sample = storage.dashboard_data(conn, since), True
        finally:
            conn.close()
    data.update(brand=brand, days=days, sample=is_sample, context=_normalize_context(context),
                generated_at=datetime.now(KST).strftime("%Y-%m-%d %H:%M KST"))
    # 수집 텍스트는 신뢰할 수 없으므로 </script> 탈출을 막고, 화면에는 textContent로만 넣는다.
    payload = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    html = TEMPLATE.read_text(encoding="utf-8").replace("__DATA__", payload)
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")
    return html
