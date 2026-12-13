"""Generic extraction: find vehicle-like objects (a VIN plus a price) anywhere in JSON or JSON-LD.

Used by browser-based sources whose page structure is not pinned down, so a layout change
degrades to fewer fields rather than zero rows.
"""
from __future__ import annotations

import json
import re
from typing import Any, Iterator

from .models import normalize_vin, to_int

_PRICE_KEYS = ("price", "internetprice", "sellingprice", "saleprice", "finalprice",
               "listprice", "displayprice", "baseprice", "askingprice")
_MILE_KEYS = ("mileage", "miles", "odometer", "mileagefromodometer")
_JSONLD_RE = re.compile(
    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.S | re.I)


def _lower_keys(d: dict) -> dict:
    return {str(k).lower(): v for k, v in d.items()}


def _pick(d: dict, keys: tuple[str, ...]) -> Any:
    for k in keys:
        if k in d and d[k] not in (None, "", 0):
            v = d[k]
            if isinstance(v, dict):  # {"value": 123} or {"price": 123} (schema.org offers)
                v = v.get("value") or v.get("price") or v.get("amount")
            return v
    return None


def walk_vehicles(node: Any, depth: int = 0) -> Iterator[dict]:
    """Yield dicts that carry a valid VIN. Nested 'offers' / 'seller' are flattened in."""
    if depth > 12:
        return
    if isinstance(node, list):
        for item in node:
            yield from walk_vehicles(item, depth + 1)
        return
    if not isinstance(node, dict):
        return
    low = _lower_keys(node)
    vin = normalize_vin(low.get("vin") or low.get("vehicleidentificationnumber"))
    if vin:
        offers = low.get("offers")
        if isinstance(offers, list) and offers:
            offers = offers[0]
        offer = _lower_keys(offers) if isinstance(offers, dict) else {}
        seller = low.get("seller") or offer.get("seller") or low.get("dealer") or {}
        seller = _lower_keys(seller) if isinstance(seller, dict) else {"name": seller}
        addr = seller.get("address") if isinstance(seller.get("address"), dict) else {}
        addr = _lower_keys(addr)
        yield {
            "vin": vin,
            "price": to_int(_pick(low, _PRICE_KEYS) or _pick(offer, _PRICE_KEYS)),
            "mileage": to_int(_pick(low, _MILE_KEYS)),
            "year": to_int(low.get("year") or low.get("modelyear") or low.get("vehiclemodeldate")),
            "make": _name(low.get("make") or low.get("brand") or low.get("manufacturer")),
            "model": _name(low.get("model")),
            "trim": _name(low.get("trim") or low.get("vehicleconfiguration")),
            "seller_name": _name(seller.get("name") or low.get("dealername")),
            "seller_zip": str(seller.get("zip") or addr.get("postalcode") or low.get("dealerzip") or "") or None,
            "url": low.get("url") or offer.get("url"),
            "id": low.get("listingid") or low.get("id") or low.get("stocknumber"),
            "raw": node,
        }
        return
    for v in node.values():
        if isinstance(v, (dict, list)):
            yield from walk_vehicles(v, depth + 1)


def _name(v: Any) -> str | None:
    if isinstance(v, dict):
        v = v.get("name")
    return str(v).strip() if v else None


def jsonld_blocks(html: str) -> list[Any]:
    out = []
    for m in _JSONLD_RE.finditer(html):
        try:
            out.append(json.loads(m.group(1).strip()))
        except json.JSONDecodeError:
            continue
    return out
