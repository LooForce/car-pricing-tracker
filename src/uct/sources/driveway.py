"""Driveway (Lithia Motors' national marketplace, driveway.com).

robots.txt allows /shop. The results page calls a JSON search API with a public key that's
embedded in the page. The collector loads the public results page in headless Chromium and
reads that response, exactly as a shopper's browser would; it never calls the API directly.

Driveway search is national (the page even ignores the ZIP we pass and uses the visitor's IP
location), so each model is searched once. The search JSON has no store name or city, only
a state. But every image URL carries a numeric dealer id (.../t_dw_iso/108894/<VIN>/...),
and each vehicle page names the dealer ("Shipping from CDJR of Seminole County, Sanford, FL").
So the first time a dealer id appears in a market state, one of its vehicle pages is loaded
and the dealer's name, city and state are cached in config/driveway_dealers.json. Cities are
mapped to markets by driveway_city_markets in targets.yaml; cars at dealers outside every
market's radius get no market.
"""
from __future__ import annotations

import base64
import html
import json
import logging
import re
from pathlib import Path

from ..models import Listing, to_int
from .base import Source

log = logging.getLogger(__name__)

SHOP = "https://www.driveway.com/shop"
API_MARK = "search-mgmt/v1/search/results"
PAGE_ITEMS = 22
_SPIN_RE = re.compile(r"spincar\.com/([^/]+)/", re.I)
_DEALER_RE = re.compile(r"/t_[a-z_]+/(\d+)/[A-HJ-NPR-Z0-9]{17}/", re.I)
_SHIP_RE = re.compile(r'data-testid="dealership-line">\s*Shipping from (.+?)</p>', re.S)
DEALERS_FILE = Path(__file__).resolve().parents[3] / "config" / "driveway_dealers.json"


def dealer_id(v: dict) -> str | None:
    img = v.get("image") or {}
    for key in ("heroUrl", "spinUrl"):
        m = _DEALER_RE.search(str(img.get(key) or ""))
        if m:
            return m.group(1)
    return None


def parse_dealer_line(page_html: str) -> dict | None:
    """'Shipping from CDJR of Seminole County, Sanford,&nbsp;FL' -> name, city, state."""
    m = _SHIP_RE.search(page_html)
    if not m:
        return None
    text = html.unescape(re.sub(r"<[^>]+>", "", m.group(1))).replace("\xa0", " ").strip()
    parts = [p.strip() for p in text.rsplit(",", 2)]
    if len(parts) != 3 or not re.fullmatch(r"[A-Z]{2}", parts[2]):
        return None
    return {"name": parts[0], "city": parts[1], "state": parts[2]}


class DealerDirectory:
    """Dealer id -> {name, city, state}, cached on disk so each dealer is looked up once."""

    def __init__(self, path: Path = DEALERS_FILE):
        self.path = path
        self.data: dict = json.loads(path.read_text()) if path.exists() else {}
        self.dirty = False

    def get(self, did: str | None) -> dict | None:
        return self.data.get(did) if did else None

    def lookup(self, session, did: str, vehicle_id: str) -> dict | None:
        if did in self.data:
            return self.data[did]
        info = None
        try:
            page, _ = session.open(f"{SHOP}/vehicle/{vehicle_id}",
                                   wait_selector='[data-testid="dealership-line"]')
            try:
                info = parse_dealer_line(page.content())
            finally:
                page.close()
        except Exception as exc:  # noqa: BLE001 - try again on a later run
            log.warning("driveway dealer %s lookup failed: %s", did, exc)
            return None
        if info:
            self.data[did] = info
            self.dirty = True
            self.save()
            log.info("driveway dealer %s = %s, %s, %s", did, info["name"], info["city"], info["state"])
        return info

    def save(self) -> None:
        if self.dirty:
            self.path.write_text(json.dumps(self.data, indent=1, sort_keys=True) + "\n")
            self.dirty = False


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


def parse_vehicle(v: dict, dealer: dict | None = None) -> Listing | None:
    dealership = v.get("dealership") or {}
    did = dealer_id(v)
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
        store_name=(dealer or {}).get("name") or slug
        or f"driveway {dealership.get('state') or ''}".strip(),
        store_city=(dealer or {}).get("city"),
        store_state=(dealer or {}).get("state") or dealership.get("state"),
        store_zip=did,
        source_listing_id=str(vid) if vid else None,
        url=f"{SHOP}/vehicle/{vid}" if vid else None,
        fees=(with_fees - price) if (with_fees and price) else to_int(v.get("shippingFee")),
        raw=v,
    )
    return lst.finalize()


class DrivewaySource(Source):
    name = "driveway"
    national = True

    def __init__(self, session, max_pages: int = 40, lookup_states: set[str] | None = None):
        self.session = session
        self.max_pages = max_pages
        self.lookup_states = lookup_states or set()
        self.dealers = DealerDirectory()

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
                did, state = dealer_id(v), (v.get("dealership") or {}).get("state")
                dealer = self.dealers.get(did)
                if dealer is None and did and state in self.lookup_states and v.get("vehicleId"):
                    dealer = self.dealers.lookup(self.session, did, str(v["vehicleId"]))
                lst = parse_vehicle(v, dealer)
                if lst and lst.vin not in seen:
                    seen.add(lst.vin)
                    new += 1
                    if lst.year in wanted:
                        yield ("listing", lst)
            if not results or new == 0 or (total and page_no * PAGE_ITEMS >= total):
                return
