"""CarMax: the public JSON behind carmax.com search (GET /cars/api/search/run).

Notes from public research on this endpoint (see README):
- `take` max is 100; page with `skip` until a short page. `totalCount` is unreliable.
- An unknown make/model slug silently widens the search, so `selectedFacets` is checked.
- `shipping=0` keeps only cars at stores within the radius (no paid transfer).
- robots.txt allows /cars/ and /cars/api/ and disallows /car/* detail pages: never fetch those.
"""
from __future__ import annotations

import logging
from urllib.parse import urlencode

from ..http import Blocked, PoliteClient
from ..models import Listing, to_int
from .base import Source

log = logging.getLogger(__name__)

BASE = "https://www.carmax.com"
SEARCH = BASE + "/cars/api/search/run"
TAKE = 100


def facets_match(payload: dict, make: str, model: str) -> bool:
    """True if CarMax understood both the make and the model (or series) slug."""
    seen = {(f.get("category"), str(f.get("value", "")).lower())
            for f in payload.get("selectedFacets") or []}
    return ("make", make) in seen and (("model", model) in seen or ("series", model) in seen)


def parse_item(item: dict, market_id: str | None = None) -> Listing | None:
    stock = item.get("stockNumber")
    lst = Listing(
        source="carmax",
        vin=item.get("vin"),
        price=to_int(item.get("basePrice")),
        original_price=to_int(item.get("originalPrice")),
        mileage=to_int(item.get("mileage")),
        year=to_int(item.get("year")),
        make=item.get("make"),
        model=item.get("model"),
        trim=item.get("trim"),
        dealer_group="KMX",
        store_name=item.get("storeName"),
        store_city=item.get("storeCity"),
        store_state=item.get("stateAbbreviation"),
        store_zip=str(item.get("storeZip") or item.get("storeId") or "") or None,
        source_listing_id=str(stock) if stock else None,
        url=f"{BASE}/car/{stock}" if stock else None,
        distance_mi=item.get("distance"),
        market_id=market_id,
        raw=item,
    )
    return lst.finalize()


def in_market(lst: Listing, market: dict) -> bool:
    """Keep only cars at stores in the market's state(s) (`states` for metros like DC).

    `shipping=0` does not hold for every ZIP: Denver searches came back padded with cars at
    stores 300-1,000 miles away (Chicago, Kansas City, Salt Lake...). Every market sits inside
    one state, so a store in another state is never local.

    CarMax's `distance` field is measured from a varying home store, not the search ZIP, so
    it can't enforce the radius. Stores CarMax returns that are well past 50 miles from the
    market center are listed per market in targets.yaml (carmax_exclude_stores).
    """
    want = {x.upper() for x in (market.get("states") or [market.get("state")]) if x}
    if want and lst.store_state and lst.store_state.upper() not in want:
        return False
    excluded = {s.lower() for s in market.get("carmax_exclude_stores") or []}
    return (lst.store_name or "").lower() not in excluded


class CarMaxSource(Source):
    name = "carmax"

    def __init__(self, client: PoliteClient, max_pages: int = 10):
        self.client = client
        self.max_pages = max_pages
        self._warm = False

    def _warm_up(self, make: str, model: str) -> None:
        # Load the public search page once so the session has the site's cookies.
        if self._warm:
            return
        try:
            self.client.get(f"{BASE}/cars/{make}/{model}",
                            headers={"Accept": "text/html,application/xhtml+xml"})
        except Blocked:
            pass  # the first hit is often refused while cookies are set; the API call decides
        self._warm = True

    def search(self, model_cfg: dict, years: list[int], market: dict):
        slug = model_cfg["carmax"]
        make, model = slug["make"], slug["model"]
        self._warm_up(make, model)
        headers = {
            "Referer": f"{BASE}/cars/{make}/{model}",
            "Sec-Fetch-Dest": "empty", "Sec-Fetch-Mode": "cors", "Sec-Fetch-Site": "same-origin",
        }
        wanted = set(years)
        for page in range(self.max_pages):
            params = {
                "uri": f"/cars/{make}/{model}", "zipCode": market["zip"],
                "radius": f"radius-{market['radius_mi']}", "shipping": 0,
                "sort": "price-asc", "skip": page * TAKE, "take": TAKE,
            }
            url = SEARCH + "?" + urlencode(params, safe="/")
            resp = self.client.get(url, headers=headers)
            if "json" not in resp.headers.get("content-type", ""):
                raise Blocked(f"carmax returned {resp.status_code} non-JSON")
            payload = resp.json()
            yield ("raw", f"{market['id']}_{make}_{model}_p{page}", payload)
            if page == 0 and not facets_match(payload, make, model):
                log.warning("carmax ignored slug %s/%s; skipping to avoid a widened search", make, model)
                return
            items = payload.get("items") or []
            dropped = 0
            for item in items:
                lst = parse_item(item, market["id"])
                if not lst or lst.year not in wanted:
                    continue
                if not in_market(lst, market):
                    dropped += 1
                    continue
                yield ("listing", lst)
            if dropped:
                log.info("carmax %s %s/%s p%d: dropped %d cars at out-of-market stores",
                         market["id"], make, model, page, dropped)
            if len(items) < TAKE:
                return
