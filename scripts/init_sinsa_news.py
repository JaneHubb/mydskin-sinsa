"""Upload templates/sinsa_news.html to Cafe24 /www/sinsa/news.html and register it in sinsa site_profile.json."""
from __future__ import annotations

import json
import os
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from run import _load_env  # noqa: E402


def main() -> None:
    _load_env(ROOT / ".env")
    import paramiko

    host = os.environ["CAFE24_HOST"]
    port = int(os.environ.get("CAFE24_PORT", "3822"))
    user = os.environ["CAFE24_USER"]
    pw = os.environ["CAFE24_PASSWORD"]
    remote_dir = os.environ.get("CAFE24_REMOTE_DIR", "www/sinsa").strip("/")

    html = (ROOT / "templates" / "sinsa_news.html").read_text(encoding="utf-8")
    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    ssh.connect(host, port=port, username=user, password=pw, timeout=20)
    try:
        sftp = ssh.open_sftp()
        remote_path = f"{remote_dir}/news.html"
        with sftp.open(remote_path, "w") as f:
            f.write(html)
        print(f"Uploaded {remote_path} ({len(html)} bytes)")

        # www/sitemap.xml에 sinsa/news.html 추가(중복 방지)
        sm_path = f"{remote_dir.rsplit('/', 1)[0]}/sitemap.xml" if "/" in remote_dir else "www/sitemap.xml"
        with sftp.open(sm_path, "r") as f:
            sm = f.read().decode("utf-8")
        news_loc = "http://www.mydskin.co.kr/sinsa/news.html"
        if news_loc not in sm and "</urlset>" in sm:
            entry = (
                "  <url>\n"
                f"    <loc>{news_loc}</loc>\n"
                "    <lastmod>2026-11-23</lastmod>\n"
                "  </url>\n</urlset>"
            )
            sm = sm.replace("</urlset>", entry, 1)
            with sftp.open(sm_path, "w") as f:
                f.write(sm)
            print(f"Updated {sm_path} with {news_loc}")
    finally:
        ssh.close()

    prof_path = ROOT / "config" / "sites" / "skin-botox" / "site_profile.json"
    if prof_path.exists():
        prof = json.loads(prof_path.read_text(encoding="utf-8"))
        pages = prof.setdefault("editable_pages", [])
        if "news.html" not in pages:
            pages.append("news.html")
            prof_path.write_text(json.dumps(prof, ensure_ascii=False, indent=2), encoding="utf-8")
            print("Added news.html to config/sites/skin-botox/site_profile.json")

    with urllib.request.urlopen("http://www.mydskin.co.kr/sinsa/news.html", timeout=15) as r:
        print("LIVE HTTP:", r.status)


if __name__ == "__main__":
    main()
