"""Carvana: the public JSON search API the carvana.com results page calls.

Carvana holds one national inventory: the car price is the same for every ZIP, and only the
shipping/delivery charge changes. So each model is searched once (national=True), and the
delivery fee, when the payload carries one, is stored in `fees`.
"""
from __future__ import annotations

import logging
import uuid

from ..http import PoliteClient
from ..models import Listing, to_int
from .base import Source

log = logging.getLogger(__name__)

API = "https://apik.carvana.io/merch/search/api/v2/search"
PAGE_SIZE = 24
HEADERS = {
    "Content-Type": "application/json",
    "Origin": "https://www.carvana.com",
    "Referer": "https://www.carvana.com/cars",
    "Sec-Fetch-Dest": "empty", "Sec-Fetch-Mode": "cors", "Sec-Fetch-Site": "cross-site",
}


def build_payload(zip5: str, page: int, filters: dict, cookie_id: str, session_id: str) -> dict:
    return {
        "analyticsData": {
            "browser": "Chrome", "clientId": "srp_ui", "deviceName": "", "isBot": False,
            "isFirstActiveSearchSession": page == 1, "isMobileDevice": False,
            "previousSearchRequestId": "", "referrer": "https://www.carvana.com/cars",
            "searchSessionId": session_id, "utmParams": {},
        },
        "browserCookieId": cookie_id,
        "dealershipId": None,
        "filters": filters,
        "pagination": {"page": page, "pageSize": PAGE_SIZE},
        "preferredAcquisitionName": "",
        "requestedFeatures": ["ExcludeFacetData", "HideImpossibleCombos"],
        "sortBy": "MostPopular",
        "zip5": zip5,
    }


def _fee(v: dict) -> int | None:
    """Delivery or shipping fee. Carvana reports it as price.transportCost for the search ZIP."""
    price = v.get("price")
    if isinstance(price, dict) and price.get("transportCost") is not None:
        return to_int(price["transportCost"])
    for container in (v, v.get("price") or {}, v.get("delivery") or {}):
        if not isinstance(container, dict):
            continue
        for key, val in container.items():
            k = key.lower()
            if ("ship" in k or "deliver" in k) and ("fee" in k or "cost" in k or "price" in k):
                fee = to_int(val)
                if fee is not None:
                    return fee
    return None


def parse_vehicle(v: dict) -> Listing | None:
    price = v.get("price")
    total = price.get("total") if isinstance(price, dict) else price
    vid = v.get("vehicleId") or v.get("id")
    lst = Listing(
        source="carvana",
        vin=v.get("vin"),
        price=to_int(total),
        mileage=to_int(v.get("mileage")),
        year=to_int(v.get("year")),
        make=v.get("make"),
        model=v.get("model"),
        trim=v.get("trim"),
        dealer_group="CVNA",
        store_name="Carvana (national)",
        source_listing_id=str(vid) if vid else None,
        url=f"https://www.carvana.com/vehicle/{vid}" if vid else None,
        fees=_fee(v),
        distance_mi=v.get("drivingMiles"),  # from the search ZIP
        location_id=str(v["locationId"]) if v.get("locationId") is not None else None,
        raw=v,
    )
    return lst.finalize()


def unwrap(payload: dict) -> dict:
    inv = (payload.get("data") or payload).get("inventory") or {}
    return inv


def location_miles(client: PoliteClient, zip5: str, pages: int = 8) -> dict[str, int]:
    """Driving miles from zip5 to each Carvana site seen in an unfiltered search from it.

    Every car carries locationId (the site where it sits) and drivingMiles from the search
    ZIP, so a few pages of all inventory from one metro place many sites relative to it.
    """
    cookie_id, session_id = str(uuid.uuid4()), str(uuid.uuid4())
    out: dict[str, int] = {}
    for page in range(1, pages + 1):
        resp = client.post(API, json=build_payload(zip5, page, {}, cookie_id, session_id), headers=HEADERS)
        if resp.status_code != 200:
            break
        vehicles = unwrap(resp.json()).get("vehicles") or []
        for v in vehicles:
            loc, miles = v.get("locationId"), to_int(v.get("drivingMiles"))
            if loc is not None and miles is not None:
                key = str(loc)
                out[key] = min(out.get(key, miles), miles)
        if not vehicles:
            break
    return out


class CarvanaSource(Source):
    name = "carvana"
    national = True

    def __init__(self, client: PoliteClient, max_pages: int = 40):
        self.client = client
        self.max_pages = max_pages

    def search(self, model_cfg: dict, years: list[int], market: dict):
        slug = model_cfg["carvana"]
        base_filter = {"makes": [{"name": slug["make"], "parentModels": [{"name": slug["model"]}]}]}
        filters = {**base_filter, "year": {"min": min(years), "max": max(years)}}
        cookie_id, session_id = str(uuid.uuid4()), str(uuid.uuid4())
        wanted, seen = set(years), set()
        for page in range(1, self.max_pages + 1):
            body = build_payload(market["zip"], page, filters, cookie_id, session_id)
            resp = self.client.post(API, json=body, headers=HEADERS)
            if resp.status_code == 400 and page == 1 and "year" in filters:
                log.info("carvana rejected the year filter; searching the model without it")
                filters = base_filter
                body = build_payload(market["zip"], page, filters, cookie_id, session_id)
                resp = self.client.post(API, json=body, headers=HEADERS)
            if resp.status_code == 400:
                return  # past the result window
            payload = resp.json()
            yield ("raw", f"{slug['make']}_{slug['model']}_p{page}", payload)
            inv = unwrap(payload)
            vehicles = inv.get("vehicles") or []
            if page == 1 and not vehicles:
                log.warning("carvana: no vehicles for %s %s; check the model name in targets.yaml",
                            slug["make"], slug["model"])
            new = 0
            for v in vehicles:
                lst = parse_vehicle(v)
                if lst and lst.vin not in seen:
                    seen.add(lst.vin)
                    new += 1
                    if lst.year in wanted:
                        yield ("listing", lst)
            pages = (inv.get("pagination") or {}).get("totalMatchedPages")
            if not vehicles or new == 0 or (pages and page >= pages):
                return
