"""Browser-based sources: Cars.com (for AutoNation and Lithia stores) and first-party
cross-checks (autonation.com, driveway.com).

These sites render listings with JavaScript and sit behind bot protection, so a real
headless Chromium (Playwright) loads the public search page the way a shopper's browser
would. If a site serves a challenge page instead of listings, the source stops and logs it:
there is no challenge solving or fingerprint spoofing.
"""
from __future__ import annotations

import json
import logging
import random
import time
from urllib.parse import urlencode
from urllib.robotparser import RobotFileParser

from ..extract import jsonld_blocks, walk_vehicles
from ..groups import GroupMatcher
from ..http import Blocked, Disallowed
from ..models import Listing, to_int
from .base import Source

log = logging.getLogger(__name__)

CHALLENGE_MARKERS = ("just a moment", "verify you are human", "access denied",
                     "are you a robot", "cf-challenge", "px-captcha")

# Reads every Cars.com result card: the JSON in data-vehicle-details plus the dealer name shown.
CARSCOM_JS = """
() => Array.from(document.querySelectorAll('[data-vehicle-details]')).map(card => {
  const root = card.closest('fuse-card, spark-card, .vehicle-card') || card;
  const dealer = root.querySelector('.dealer-name, [data-qa="dealer-name"], .vehicle-dealer');
  const link = root.querySelector('a[href*="/vehicledetail/"]');
  return {
    details: card.getAttribute('data-vehicle-details'),
    listing_id: card.getAttribute('data-listing-id') || root.getAttribute('data-listing-id'),
    dealer_name: dealer ? dealer.innerText.trim() : null,
    href: link ? link.getAttribute('href') : null,
  };
})
"""


class BrowserSession:
    """One shared headless Chromium for all browser sources in a run."""

    def __init__(self, throttle_s: float = 4.0, headless: bool = True):
        from playwright.sync_api import sync_playwright  # imported lazily: optional dependency
        self.throttle_s = throttle_s
        self._pw = sync_playwright().start()
        self.browser = self._pw.chromium.launch(headless=headless)
        self.context = self.browser.new_context(locale="en-US", viewport={"width": 1366, "height": 900})
        self.context.set_default_timeout(45000)
        self.context.set_default_navigation_timeout(60000)
        self._robots: dict[str, RobotFileParser] = {}
        self._last = 0.0

    def allowed(self, url: str) -> bool:
        from urllib.parse import urlsplit
        p = urlsplit(url)
        base = f"{p.scheme}://{p.netloc}"
        if base not in self._robots:
            rp = RobotFileParser()
            try:
                r = self.context.request.get(base + "/robots.txt", timeout=20000)
                rp.parse(r.text().splitlines() if r.ok else [])
            except Exception:  # noqa: BLE001 - unreachable robots.txt means no rules
                rp.parse([])
            self._robots[base] = rp
        return self._robots[base].can_fetch("*", url)

    def open(self, url: str, capture_json: bool = False, wait_selector: str | None = None,
             on_page=None):
        """Load a page politely. Returns (page, captured_json_list). Caller closes the page."""
        if not self.allowed(url):
            raise Disallowed(url)
        delay = self._last + self.throttle_s + random.uniform(0, self.throttle_s / 2) - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        self._last = time.monotonic()
        page = self.context.new_page()
        if on_page:
            on_page(page)
        captured: list = []
        if capture_json:
            def on_response(resp):
                if "json" in (resp.headers.get("content-type") or ""):
                    try:
                        captured.append(resp.json())
                    except Exception:  # noqa: BLE001 - bodies of redirects etc.
                        pass
            page.on("response", on_response)
        resp = page.goto(url, wait_until="domcontentloaded", timeout=45000)
        if wait_selector:
            try:
                page.wait_for_selector(wait_selector, timeout=20000)
            except Exception:  # noqa: BLE001 - checked below
                pass
        else:
            page.wait_for_timeout(4000)
        title = (page.title() or "").lower()
        body = (page.content()[:5000] or "").lower()
        if (resp is not None and resp.status in (401, 403)) or any(m in title or m in body[:2000] for m in CHALLENGE_MARKERS):
            page.close()
            raise Blocked(f"challenge or block page at {url}")
        return page, captured

    def open_for_json(self, url: str, url_mark: str, timeout_ms: int = 30000) -> list:
        """Load a page and return the JSON bodies of responses whose URL contains url_mark."""
        page, captured = None, []
        try:
            page, _ = self.open(url, capture_json=False, wait_selector=None, on_page=lambda pg: pg.on(
                "response", lambda r: captured.append(r) if url_mark in r.url and r.request.method != "OPTIONS" else None))
            deadline = timeout_ms / 1000
            waited = 0.0
            while not captured and waited < deadline:
                page.wait_for_timeout(500)
                waited += 0.5
            page.wait_for_timeout(1500)  # the page sometimes sends the call twice
            out = []
            for r in captured:
                try:
                    out.append(r.json())
                except Exception:  # noqa: BLE001 - preflight or empty body
                    pass
            return out
        finally:
            if page is not None:
                page.close()

    def close(self) -> None:
        self.context.close()
        self.browser.close()
        self._pw.stop()


def parse_carscom_card(card: dict, matcher: GroupMatcher, market_id: str | None) -> Listing | None:
    try:
        d = json.loads(card.get("details") or "{}")
    except json.JSONDecodeError:
        return None
    seller = d.get("seller") or {}
    dealer_name = card.get("dealer_name") or seller.get("name")
    lid = card.get("listing_id") or d.get("listingId")
    lst = Listing(
        source="carscom",
        vin=d.get("vin"),
        price=to_int(d.get("price")),
        mileage=to_int(d.get("mileage")),
        year=to_int(d.get("year")),
        make=d.get("make"),
        model=d.get("model"),
        trim=d.get("trim"),
        dealer_group=matcher.match(dealer_name),
        store_name=dealer_name or (f"cars.com seller {seller.get('customerId')}" if seller.get("customerId") else None),
        store_zip=seller.get("zip"),
        source_listing_id=str(lid) if lid else None,
        url=f"https://www.cars.com/vehicledetail/{lid}/" if lid else None,
        market_id=market_id,
        raw={**d, "_dealer_name": dealer_name},
    )
    if d.get("stockType") and str(d["stockType"]).lower() == "new":
        return None
    return lst.finalize()


class CarsComSource(Source):
    name = "carscom"

    def __init__(self, session: BrowserSession, matcher: GroupMatcher, max_pages: int = 10,
                 keep_other_dealers: bool = False):
        self.session = session
        self.matcher = matcher
        self.max_pages = max_pages
        # Other franchised dealers are useful market context but multiply volume; off by default.
        self.keep_other = keep_other_dealers

    def search(self, model_cfg: dict, years: list[int], market: dict):
        slug = model_cfg["carscom"]
        wanted = set(years)
        for page_no in range(1, self.max_pages + 1):
            params = {
                "makes[]": slug["make"], "models[]": slug["model"], "stock_type": "used",
                "year_min": min(years), "year_max": max(years), "zip": market["zip"],
                "maximum_distance": market["radius_mi"], "page_size": 100, "page": page_no,
                "sort": "list_price",
            }
            url = "https://www.cars.com/shopping/results/?" + urlencode(params)
            page, _ = self.session.open(url, wait_selector="[data-vehicle-details]")
            try:
                cards = page.evaluate(CARSCOM_JS)
            finally:
                page.close()
            yield ("raw", f"{market['id']}_{slug['model']}_p{page_no}", cards)
            for card in cards:
                lst = parse_carscom_card(card, self.matcher, market["id"])
                if lst and lst.year in wanted and (lst.dealer_group or self.keep_other):
                    yield ("listing", lst)
            if len(cards) < 100:
                return


class CaptureSource(Source):
    """First-party dealer sites (autonation.com, driveway.com): load a public search URL and
    pull every vehicle object (VIN + price) out of the page's JSON responses and JSON-LD.

    The URL template comes from config (`cross_check` in targets.yaml) with {zip}, {make},
    {model}, {radius} placeholders, so a site redesign is a config change, not a code change.
    """

    def __init__(self, name: str, group: str, url_template: str, session: BrowserSession,
                 slug_key: str | None = None):
        self.name = name
        self.group = group
        self.url_template = url_template
        self.session = session
        self.slug_key = slug_key or name

    def search(self, model_cfg: dict, years: list[int], market: dict):
        slug = model_cfg.get(self.slug_key) or {
            "make": model_cfg["make"].lower(), "model": model_cfg["model"].lower().replace(" ", "-")}
        url = self.url_template.format(zip=market["zip"], radius=market["radius_mi"],
                                       make=slug["make"], model=slug["model"])
        page, captured = self.session.open(url, capture_json=True)
        try:
            page.wait_for_timeout(3000)
            html = page.content()
        finally:
            page.close()
        blobs = captured + jsonld_blocks(html)
        yield ("raw", f"{market['id']}_{slug['model']}", blobs)
        wanted, seen = set(years), set()
        for blob in blobs:
            for v in walk_vehicles(blob):
                if v["vin"] in seen:
                    continue
                seen.add(v["vin"])
                lst = Listing(
                    source=self.name, vin=v["vin"], price=v["price"], mileage=v["mileage"],
                    year=v["year"], make=v["make"], model=v["model"], trim=v["trim"],
                    dealer_group=self.group, store_name=v["seller_name"] or self.name,
                    store_zip=v["seller_zip"], source_listing_id=str(v["id"]) if v["id"] else None,
                    url=v["url"], market_id=market["id"], raw=v["raw"],
                ).finalize()
                if lst and (lst.year in wanted or lst.year is None):
                    yield ("listing", lst)
