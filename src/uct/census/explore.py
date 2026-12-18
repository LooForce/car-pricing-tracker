"""One-off: save the raw shape of each source's whole-inventory search so the census parsers
can be written against real payloads. Output goes to census/explore/."""
from __future__ import annotations

import base64, gzip, json, sys, uuid
from pathlib import Path
from urllib.parse import urlencode

from ..http import PoliteClient
from ..sources.browser import BrowserSession
from ..sources.carvana import API as CVNA_API, HEADERS as CVNA_HEADERS, build_payload

OUT = Path("census/explore")


def dump(name, obj):
    OUT.mkdir(parents=True, exist_ok=True)
    with gzip.open(OUT / f"{name}.json.gz", "wt") as f:
        json.dump(obj, f)
    print("saved", name, len(json.dumps(obj)), flush=True)


def main():
    c = PoliteClient(4)
    # Carvana: national inventory with facet data
    try:
        body = build_payload("75201", 1, {}, str(uuid.uuid4()), str(uuid.uuid4()))
        body["requestedFeatures"] = ["HideImpossibleCombos"]
        r = c.post(CVNA_API, json=body, headers=CVNA_HEADERS)
        dump("carvana_facets", {"status": r.status_code, "body": r.json() if "json" in r.headers.get("content-type", "") else r.text[:3000]})
        body["pagination"]["pageSize"] = 100
        r = c.post(CVNA_API, json=body, headers=CVNA_HEADERS)
        d = r.json() if "json" in r.headers.get("content-type", "") else {}
        inv = (d.get("data") or d).get("inventory") or {}
        print("carvana pageSize=100 ->", r.status_code, len(inv.get("vehicles") or []), inv.get("pagination"), flush=True)
    except Exception as e:  # noqa: BLE001
        print("carvana failed", e, flush=True)
    c.close()

    b = BrowserSession(4)
    # Driveway: all used, national
    try:
        q = {"filters": {"vehicle_condition": ["Used", "CPO"], "makeModelTrims": [], "price_drop": False, "low_mileage": False},
             "search_query": "", "sort": "", "currentPage": 1, "user_location": {"postalCode": "75201", "state": "TX"}}
        url = "https://www.driveway.com/shop?filters=" + base64.b64encode(json.dumps(q, separators=(",", ":")).encode()).decode()
        payloads = b.open_for_json(url, "search-mgmt/v1/search")
        dump("driveway_all", payloads)
    except Exception as e:  # noqa: BLE001
        print("driveway failed", e, flush=True)
    # Capital One: candidate all-used city pages
    for u in ["https://www.capitalone.com/cars/used/in-dallas-tx",
              "https://www.capitalone.com/cars/used-cars/in-dallas-tx",
              "https://www.capitalone.com/cars/used-toyota/in-dallas-tx",
              "https://www.capitalone.com/cars/used-toyota-rav4/in-dallas-tx"]:
        try:
            page, _ = b.open(u, wait_selector="astro-island")
            html = page.content(); title = page.title(); final = page.url
            page.close()
            dump("c1_" + u.rsplit("/cars/", 1)[1].replace("/", "_"), {"url": u, "final": final, "title": title, "html": html})
        except Exception as e:  # noqa: BLE001
            print("c1 failed", u, e, flush=True)
    b.close()


if __name__ == "__main__":
    sys.exit(main())
