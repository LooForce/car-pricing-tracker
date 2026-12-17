"""Capital One Auto Navigator (capitalone.com/cars): dealer inventory, including AutoNation's
and some Lithia stores, on public city/model/year landing pages.

Why this source: autonation.com refuses automated browsers and disallows its search pages
in robots.txt, and Cars.com challenges every automated visit. Auto Navigator's landing pages
(/cars/used-<year>-<make>-<model>/in-<city>-<st>) are allowed by its robots.txt
(only /cars/search?filters=ey..., /cars/prequalify? and /cars/idplogin are disallowed) and
render server-side. Each page embeds its listings as JSON in the page's component props,
21 per page, with ?page=N for more. The page's own search radius is 25 miles.

Each listing carries VIN, dealer name and id, city, state, mileage, days in inventory, the
dealer's price before fees (inventoryPrice) and with fees (dealerAdvertisedPrice).
"""
from __future__ import annotations

import html as htmllib
import json
import logging
import math
import re

from ..groups import GroupMatcher
from ..models import Listing, to_int
from .base import Source

log = logging.getLogger(__name__)

BASE = "https://www.capitalone.com/cars"
PER_PAGE = 21
_PROPS_RE = re.compile(r'props="([^"]*)"')


def _dec(v):
    """Undo the [type, value] wrapping the page uses for component props."""
    if isinstance(v, list) and len(v) == 2 and isinstance(v[0], int):
        t, x = v
        if t == 1:
            return [_dec(i) for i in x]
        return {k: _dec(y) for k, y in x.items()} if isinstance(x, dict) else x
    if isinstance(v, dict):
        return {k: _dec(y) for k, y in v.items()}
    return v


def extract_listings(page_html: str) -> tuple[list[dict], int | None]:
    """Return (listings, total count) from a landing page's embedded props."""
    for raw in _PROPS_RE.findall(page_html):
        if "initialListings" not in raw:
            continue
        try:
            props = _dec(json.loads(htmllib.unescape(raw)))
        except (json.JSONDecodeError, AttributeError, TypeError):
            continue
        il = props.get("initialListings") or {}
        if not isinstance(il, dict):
            continue
        listings = list(il.get("listings") or [])
        banner = ((il.get("ads") or {}).get("dealerBanner") or {}).get("listings") or []
        total = to_int((il.get("header") or {}).get("count"))
        return listings + list(banner), total
    return [], None


def landing_url(year: int, make: str, model: str, city_slug: str, page: int) -> str:
    url = f"{BASE}/used-{year}-{make}-{model}/in-{city_slug}"
    return url if page == 1 else f"{url}?page={page}"


def parse_listing(item: dict, matcher: GroupMatcher, market_id: str | None) -> Listing | None:
    name = (item.get("dealershipName") or "").strip()
    with_fees = to_int(item.get("dealerAdvertisedPrice"))
    before_fees = to_int(item.get("inventoryPrice")) or with_fees
    vin = item.get("vin")
    lst = Listing(
        source="capitalone",
        vin=vin,
        price=before_fees or None,
        mileage=to_int(item.get("mileage")),
        year=to_int(item.get("year")),
        make=item.get("make"),
        model=item.get("model"),
        trim=item.get("trim"),
        dealer_group=matcher.match(name),
        store_name=name or None,
        store_city=item.get("city"),
        store_state=item.get("stateCode"),
        store_zip=str(item.get("dealershipId") or "") or None,  # dealer id stands in for ZIP
        source_listing_id=vin,
        url=(f"{BASE}/vehicle-details/{item.get('year')}/{item.get('make')}/{item.get('model')}/"
             f"{(item.get('trim') or '').replace(' ', '+')}/{vin}") if vin else None,
        fees=(with_fees - before_fees) if (with_fees and before_fees and with_fees > before_fees) else None,
        distance_mi=float(item["dealershipDistance"]) if item.get("dealershipDistance") else None,
        market_id=market_id,
        raw=item,
    )
    return lst.finalize()


class CapitalOneSource(Source):
    name = "capitalone"

    def __init__(self, session, matcher: GroupMatcher, max_pages: int = 10,
                 keep_other_dealers: bool = False):
        self.session = session
        self.matcher = matcher
        self.max_pages = max_pages
        self.keep_other = keep_other_dealers

    def search(self, model_cfg: dict, years: list[int], market: dict):
        """Search the center city page and each suburb page, and keep cars within the market
        radius. Auto Navigator pages search 25 miles, so suburbs extend reach to ~50 miles."""
        city = market.get("c1_city")
        if not city:
            log.warning("capitalone: market %s has no c1_city slug; skipping", market["id"])
            return
        radius = float(market.get("radius_mi", 50))
        pages_to_search = [(city, 0.0)] + [
            (sub["city"], float(sub["offset_mi"])) for sub in market.get("c1_suburbs") or []]
        slug = model_cfg.get("capitalone") or {
            "make": model_cfg["make"].lower(), "model": model_cfg["model"].lower().replace(" ", "-")}
        for year in years:
            seen: set[str] = set()  # one car can appear on several overlapping city pages
            for page_city, offset in pages_to_search:
                yield from self._search_city(slug, year, market, page_city, offset, radius, seen)

    def _search_city(self, slug, year, market, page_city, offset, radius, seen):
        pages = self.max_pages
        for page_no in range(1, self.max_pages + 1):
            if page_no > pages:
                break
            url = landing_url(year, slug["make"], slug["model"], page_city, page_no)
            page, _ = self.session.open(url, wait_selector="astro-island, [data-testid='vehicle-image']")
            try:
                content = page.content()
            finally:
                page.close()
            items, total = extract_listings(content)
            yield ("raw", f"{market['id']}_{page_city}_{slug['model']}_{year}_p{page_no}", items)
            if total is not None and page_no == 1:
                needed = math.ceil(total / PER_PAGE)
                if needed > self.max_pages:
                    log.warning("capitalone: %s %s %s in %s has %d cars; only the first %d pages "
                                "(%d cars) are read", year, slug["make"], slug["model"], page_city,
                                total, self.max_pages, self.max_pages * PER_PAGE)
                pages = min(self.max_pages, max(1, needed))
            new = 0
            for item in items:
                lst = parse_listing(item, self.matcher, market["id"])
                if not lst or lst.year != year or "no_price" in lst.flags:
                    continue
                if lst.vin in seen:
                    continue
                new += 1
                # Upper bound on the car's distance from the market center.
                if lst.distance_mi is not None:
                    lst.distance_mi = round(lst.distance_mi + offset, 1)
                    if lst.distance_mi > radius:
                        continue
                elif offset > 0:
                    continue
                seen.add(lst.vin)
                if lst.dealer_group in ("AN", "LAD") or self.keep_other:
                    yield ("listing", lst)
            if not items or new == 0:
                break
