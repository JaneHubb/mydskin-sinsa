"""의존성 없는 HTTP GET(헬스체크·온보딩용). 실패는 예외 대신 status=0으로 돌려준다."""
from __future__ import annotations

import urllib.error
import urllib.request
from dataclasses import dataclass


@dataclass
class Response:
    status: int
    text: str = ""


class HttpClient:
    def __init__(self, timeout: float = 15.0, user_agent: str = "Mozilla/5.0 (compatible; geo-healthcheck)"):
        self.timeout, self.user_agent = timeout, user_agent

    def get(self, url: str) -> Response:
        req = urllib.request.Request(url, headers={"User-Agent": self.user_agent})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return Response(r.status, r.read().decode(r.headers.get_content_charset() or "utf-8", "replace"))
        except urllib.error.HTTPError as e:
            return Response(e.code)
        except Exception:
            return Response(0)
