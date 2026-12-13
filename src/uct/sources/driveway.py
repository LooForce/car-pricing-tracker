"""Driveway (Lithia Motors' national marketplace, driveway.com).

robots.txt allows /shop. The results page calls a JSON search API with a public key that's
embedded in the page. The collector loads the public results page in headless Chromium and
reads that response, exactly as a shopper's browser would; it never calls the API directly.

Driveway search is national: the ZIP only reorders results, nearest first. So each model is
searched once, and every car carries its store's state (dealership.state). Markets are then
assigned by state in v_latest_by_market. The JSON has no store name or ZIP; the dealer slug
in the 360-spin image URL (e.g. 'lithiatoyotaofredding') stands in for the store.
"""
from __future__ import annotations

import base64
import json
import logging
import re

from ..models import Listing, to_int
from .base import Source

log = logging.getLogger(__name__)

SHOP = "https://www.driveway.com/shop"
API_MARK = "search-mgmt/v1/search/results"
PAGE_ITEMS = 22
_SPIN_RE = re.compile(r"spincar\.com/([^/]+)/", re.I)


def search_url(make: str, model: str, zip5: str, state: str, page: int) -> str:
    q = {
        "filters": {"vehicle_condition": ["Used", "CPO"],
                    "makeModelTrims": [{"make": make, "models": [{"model": model, "trims": []}]}],
                    "price_drop": False, "low_mileage": False},
        "search_query": "", "sort": "", "currentPage": page,
        "user_location": {"postalCode": zip5, "state": state},
    }
    token = base64.b64encode(json.dumps(q, separators=(",", ":")).encode()).decode()
    return f"{SHOP}?filters={token}"


def store_slug(v: dict) -> str | None:
    img = v.get("image") or {}
    for key in ("spinUrl", "heroUrl"):
        m = _SPIN_RE.search(str(img.get(key) or ""))
        if m:
            return m.group(1).lower()
    return None


def parse_vehicle(v: dict) -> Listing | None:
    dealership = v.get("dealership") or {}
    price = to_int(v.get("price"))
    with_fees = to_int(v.get("priceWithFees"))
    prev = v.get("previousPriceInCents")
    vid = v.get("vehicleId")
    slug = store_slug(v)
    lst = Listing(
        source="driveway",
        vin=v.get("vin"),
        price=price,
        original_price=to_int(prev / 100) if isinstance(prev, (int, float)) and prev else None,
        mileage=to_int(v.get("mileage")),
        year=to_int(v.get("year")),
        make=v.get("make"),
        model=v.get("model"),
        trim=v.get("trim"),
        dealer_group="LAD",
        store_name=slug or f"driveway {dealership.get('state') or ''}".strip(),
        store_state=dealership.get("state"),
        source_listing_id=str(vid) if vid else None,
        url=f"{SHOP}/vehicle/{vid}" if vid else None,
        fees=(with_fees - price) if (with_fees and price) else to_int(v.get("shippingFee")),
        raw=v,
    )
    return lst.finalize()


class DrivewaySource(Source):
    name = "driveway"
    national = True

    def __init__(self, session, max_pages: int = 40):
        self.session = session
        self.max_pages = max_pages

    def search(self, model_cfg: dict, years: list[int], market: dict):
        slug = model_cfg.get("driveway") or {"make": model_cfg["make"], "model": model_cfg["model"]}
        wanted, seen = set(years), set()
        for page_no in range(1, self.max_pages + 1):
            url = search_url(slug["make"], slug["model"], market["zip"], market.get("state", ""), page_no)
            payloads = self.session.open_for_json(url, API_MARK)
            results, total = [], None
            for p in payloads:
                exact = (p or {}).get("exactMatch") or {}
                results.extend(exact.get("results") or [])
                total = (exact.get("pageInfo") or {}).get("totalItems") or total
            yield ("raw", f"{slug['model']}_p{page_no}", payloads)
            new = 0
            for v in results:
                lst = parse_vehicle(v)
                if lst and lst.vin not in seen:
                    seen.add(lst.vin)
                    new += 1
                    if lst.year in wanted:
                        yield ("listing", lst)
            if not results or new == 0 or (total and page_no * PAGE_ITEMS >= total):
                return
