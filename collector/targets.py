"""config/targets.json 로더: 브랜드 1개 · 키워드(수집 시간대) · 사이트(수정 대상) 3단 구조."""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path


class TargetError(ValueError):
    pass


class Targets:
    def __init__(self, data: dict):
        self.data = data
        self.brand = data["brand"]
        self.keywords = data["keywords"]
        self.sites = data["sites"]
        for k in self.keywords:
            if k["site"] not in self.sites:
                raise TargetError(f"키워드 '{k['keyword']}'의 사이트 '{k['site']}'가 sites에 없습니다")
            if k.get("hour_parity") not in ("even", "odd", None):
                raise TargetError(f"hour_parity는 even|odd: {k}")

    @classmethod
    def load(cls, path: str | Path) -> "Targets":
        return cls(json.loads(Path(path).read_text(encoding="utf-8")))

    # ----- 키워드 -----
    def keyword_for_hour(self, now: datetime) -> dict:
        """KST 짝수 시각 → even 키워드, 홀수 시각 → odd 키워드."""
        parity = "even" if now.hour % 2 == 0 else "odd"
        hits = [k for k in self.keywords if k.get("hour_parity") == parity]
        if not hits:
            raise TargetError(f"{now:%H}시({parity})에 배정된 키워드가 없습니다")
        return hits[0]

    def keyword(self, name: str) -> dict:
        for k in self.keywords:
            if k["keyword"].casefold() == name.casefold():
                return k
        raise TargetError(f"알 수 없는 키워드: {name} (가능: {[k['keyword'] for k in self.keywords]})")

    def keywords_for_site(self, site_id: str) -> list[str]:
        return [k["keyword"] for k in self.keywords if k["site"] == site_id]

    # ----- 사이트 -----
    def site(self, site_id: str) -> dict:
        """사이트 설정 + 브랜드 공통값을 합친 평면 dict(OnboardingInput·수집기·대시보드 공용)."""
        if site_id not in self.sites:
            raise TargetError(f"알 수 없는 사이트: {site_id} (가능: {list(self.sites)})")
        s, b = self.sites[site_id], self.brand
        return {**s, "site_id": site_id, "brand": b["name"], "brand_aliases": b["aliases"],
                "alias_all_of": b.get("alias_all_of", []), "brand_domains": b.get("brand_domains", []),
                "keywords": self.keywords_for_site(site_id),
                "drive_folder_id": s.get("drive_folder_id") or b.get("drive_folder_id", ""),
                "dashboard_repo": s.get("dashboard_repo") or b.get("dashboard_repo", "")}

    def repo_connected(self, site_id: str) -> bool:
        s = self.sites[site_id]
        return bool(s.get("repo")) or s.get("deploy_mode") == "cafe24_sftp"
