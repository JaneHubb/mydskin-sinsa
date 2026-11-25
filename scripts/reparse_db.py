"""저장된 raw JSON 파일을 최신 parser.py와 targets.json 기준으로 재파싱해 geo.db를 갱신한다."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from collector import parser, storage  # noqa: E402
from collector.targets import Targets  # noqa: E402


def main() -> None:
    targets = Targets.load(ROOT / "config" / "targets.json")
    matcher = parser.BrandMatcher(targets.brand["aliases"], targets.brand.get("alias_all_of"))
    domains = targets.brand["brand_domains"]

    for site_id in targets.sites:
        data_dir = ROOT / "data" / site_id
        raw_files = sorted((data_dir / "raw").rglob("*.json")) if (data_dir / "raw").exists() else []
        if not raw_files:
            print(f"[{site_id}] raw 파일 없음")
            continue

        db_path = data_dir / "geo.db"
        conn = storage.connect(db_path)
        old_rows = {(r["run_id"], r["turn_index"]): dict(r)
                    for r in conn.execute("SELECT run_id, turn_index, cited, mentioned, recommended, rank FROM results")}

        changed = 0
        rec_sessions: set[str] = set()
        cited_sessions: set[str] = set()
        mention_no_rec: list[str] = []

        for rf in raw_files:
            raw = json.loads(rf.read_text(encoding="utf-8"))
            rows = parser.parse_raw(raw, matcher, domains, str(rf))
            storage.insert_rows(conn, rows)
            for r in rows:
                if r["cited"]:
                    cited_sessions.add(r["run_id"])
                if r["recommended"]:
                    rec_sessions.add(r["run_id"])
                if r["mentioned"] and not r["recommended"]:
                    mention_no_rec.append(f"{r['ts'][:16]} | {r['keyword']} | {r['question']} | match={r['brand_match']}")
                old = old_rows.get((r["run_id"], r["turn_index"]))
                if old and any(old[k] != r[k] for k in ("cited", "mentioned", "recommended", "rank")):
                    changed += 1
                    print(
                        f"  [변경] {r['ts'][:16]} {r['keyword']} T{r['turn_index']}: "
                        f"cited {old['cited']}->{r['cited']}, rec {old['recommended']}->{r['recommended']}, rank {old['rank']}->{r['rank']}"
                    )

        conn.close()
        print(f"[{site_id}] raw {len(raw_files)}건 재파싱 완료 | 변경 {changed}턴 | 인용 세션 {len(cited_sessions)} | 추천 세션 {len(rec_sessions)}")
        for line in mention_no_rec:
            print(f"  [언급만 되고 추천 미집계] {line}")


if __name__ == "__main__":
    main()
