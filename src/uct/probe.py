"""Developer tool: load a public page in headless Chromium and report which JSON responses
carry vehicles (17-character VINs). Used to find how a new source delivers its listings.

    python -m uct.probe URL [URL ...]      # writes reports/probe/<host>.json
"""
from __future__ import annotations

import json
import hashlib
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

VIN = re.compile(r"\b[A-HJ-NPR-Z0-9]{17}\b")
OUT = Path(__file__).resolve().parents[2] / "reports" / "probe"


def probe(url: str) -> dict:
    from playwright.sync_api import sync_playwright
    found, other = [], []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page = browser.new_context(locale="en-US").new_page()

        def on_response(r):
            ct = r.headers.get("content-type") or ""
            if "json" not in ct:
                return
            try:
                body = r.text()
            except Exception:  # noqa: BLE001
                return
            vins = set(VIN.findall(body))
            entry = {"url": r.url, "method": r.request.method, "status": r.status,
                     "vins": len(vins), "bytes": len(body)}
            if vins:
                entry["request_body"] = (r.request.post_data or "")[:3000]
                entry["sample"] = body[:6000]
                found.append(entry)
            else:
                other.append(entry)

        page.on("response", on_response)
        resp = page.goto(url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(8000)
        html = page.content()
        result = {
            "url": url, "final_url": page.url, "status": resp.status if resp else None,
            "title": page.title(), "html_vins": len(set(VIN.findall(html))),
            "next_data": bool(re.search(r'id="__NEXT_DATA__"', html)),
            "json_with_vins": found, "other_json": other[:40],
            "html_head": html[:3000],
        }
        import gzip
        OUT.mkdir(parents=True, exist_ok=True)
        key = urlsplit(url).netloc.replace(".", "_") + "_" + hashlib.md5(url.encode()).hexdigest()[:8]
        (OUT / f"{key}.html.gz").write_bytes(gzip.compress(html.encode()))
        browser.close()
    return result


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    for url in sys.argv[1:]:
        res = probe(url)
        name = urlsplit(url).netloc.replace(".", "_") + "_" + hashlib.md5(url.encode()).hexdigest()[:8]
        (OUT / f"{name}.json").write_text(json.dumps(res, indent=2))
        print(url, "->", res["status"], res["title"], "| html VINs:", res["html_vins"],
              "| JSON calls with VINs:", [(e["method"], e["url"][:150], e["vins"]) for e in res["json_with_vins"]])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
