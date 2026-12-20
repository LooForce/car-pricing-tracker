"""Popularity census: count used inventory across ALL models, not only the 10 targets.

Purpose: rank the most popular used cars from scraped data, with published rankings only as
a cross-check. Run from .github/workflows/census.yml. Every step writes to
census/data/<date>/ so each run is a dated, reproducible snapshot.

Steps (each a subcommand):
  carmax    every used car at CarMax stores in each metro (JSON API, 100 per page).
            Per car: VIN, year, make, model, store, lastMadeSaleableDate, isReserved.
  carvana   Carvana's whole national inventory (JSON API, 100 per page).
            Per car: VIN, year, make, model, isPurchasePending.
  c1makes   Capital One Auto Navigator, every dealer in each metro (25-mile page): make
            counts from the all-used page, then model counts from each top make's page.
  c1models  For the candidate models: per metro, 25/50-mile counts, the "recent arrivals"
            count and model-year counts from the model's page.
  driveway  For the candidate models: Driveway's (Lithia) national used count per model.
  candidates  Build census/data/<date>/candidates.json from the steps above.

The same politeness rules as the daily scrape apply: one request at a time per site with a
4-6 second gap, robots.txt checked, and a block stops that source.
"""
from __future__ import annotations

import argparse
import base64
import gzip
import html as htmllib
import json
import logging
import re
import sys
import time
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

import yaml

from ..http import Blocked, PoliteClient
from .normalize import model_key

log = logging.getLogger("census")
ROOT = Path(__file__).resolve().parents[3]
CFG = yaml.safe_load((ROOT / "config" / "targets.yaml").read_text())
MARKETS = CFG["markets"]
THROTTLE = 4


def outdir(date: str | None = None) -> Path:
    d = ROOT / "census" / "data" / (date or datetime.now(timezone.utc).strftime("%Y-%m-%d"))
    d.mkdir(parents=True, exist_ok=True)
    return d


def write_jsonl(path: Path, rows) -> int:
    n = 0
    with gzip.open(path, "wt") as f:
        for r in rows:
            f.write(json.dumps(r, separators=(",", ":")) + "\n")
            n += 1
            if n % 2000 == 0:
                f.flush()
    return n


def stamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------- CarMax
CMX = "https://www.carmax.com/cars/api/search/run"


def carmax_rows(market: dict, client: PoliteClient, max_pages: int = 150):
    states = {s.upper() for s in (market.get("states") or [market["state"]])}
    excluded = {s.lower() for s in market.get("carmax_exclude_stores") or []}
    headers = {"Referer": "https://www.carmax.com/cars", "Sec-Fetch-Dest": "empty",
               "Sec-Fetch-Mode": "cors", "Sec-Fetch-Site": "same-origin"}
    seen, total, dropped = set(), None, 0
    for page in range(max_pages):
        params = {"uri": "/cars", "zipCode": market["zip"], "radius": f"radius-{market['radius_mi']}",
                  "shipping": 0, "sort": "price-asc", "skip": page * 100, "take": 100}
        resp = client.get(CMX + "?" + urlencode(params, safe="/"), headers=headers)
        if "json" not in resp.headers.get("content-type", ""):
            raise Blocked(f"carmax {resp.status_code} non-JSON")
        payload = resp.json()
        if page == 0:
            total = payload.get("totalCount")
            log.info("carmax %s: totalCount %s", market["id"], total)
        items = payload.get("items") or []
        for it in items:
            vin = it.get("vin")
            if not vin or vin in seen:
                continue
            seen.add(vin)
            st = (it.get("stateAbbreviation") or "").upper()
            if (st and st not in states) or (it.get("storeName") or "").lower() in excluded:
                dropped += 1
                continue
            yield {"src": "carmax", "market": market["id"], "vin": vin, "year": it.get("year"),
                   "make": it.get("make"), "model": it.get("model"), "trim": it.get("trim"),
                   "key": model_key(it.get("make"), it.get("model")),
                   "price": it.get("basePrice"), "miles": it.get("mileage"),
                   "store": it.get("storeName"), "state": st,
                   "listed": it.get("lastMadeSaleableDate"), "new_arrival": it.get("isNewArrival"),
                   "reserved": it.get("isReserved"), "saleable": it.get("isSaleable"),
                   "coming_soon": it.get("isComingSoon")}
        if len(items) < 100:
            break
    log.info("carmax %s: %d kept, %d at out-of-market stores dropped", market["id"],
             len(seen) - dropped, dropped)


def cmd_carmax(args):
    out = outdir(args.date)
    client = PoliteClient(THROTTLE)
    meta = {}

    def gen():
        for m in MARKETS:
            if args.markets and m["id"] not in args.markets:
                continue
            n0 = time.monotonic()
            cnt = 0
            try:
                for r in carmax_rows(m, client):
                    cnt += 1
                    yield r
            except Blocked as e:
                log.warning("carmax blocked in %s: %s", m["id"], e)
                meta[m["id"]] = {"error": str(e)}
                return
            meta[m["id"]] = {"rows": cnt, "seconds": round(time.monotonic() - n0)}

    n = write_jsonl(out / "carmax.jsonl.gz", gen())
    (out / "carmax_meta.json").write_text(json.dumps({"finished": stamp(), "rows": n, "markets": meta}, indent=1))
    log.info("carmax: %d rows", n)


# ---------------------------------------------------------------- Carvana
CARVANA_MAKES = [
    "Acura", "Alfa Romeo", "Audi", "BMW", "Buick", "Cadillac", "Chevrolet", "Chrysler", "Dodge",
    "FIAT", "Fisker", "Ford", "Genesis", "GMC", "Honda", "Hyundai", "INFINITI", "Jaguar", "Jeep",
    "Kia", "Land Rover", "Lexus", "Lincoln", "Lucid", "MAZDA", "Maserati", "MINI", "Mercedes-Benz",
    "Mitsubishi", "Nissan", "Polestar", "Porsche", "Ram", "Rivian", "smart", "Subaru", "Tesla",
    "Toyota", "Volkswagen", "Volvo", "Scion", "Saturn", "Pontiac", "Mercury", "Hummer", "Suzuki",
    "Bentley", "Lamborghini", "Ferrari", "Aston Martin", "Rolls-Royce", "McLaren", "VinFast",
]
CARVANA_WINDOW = 9000   # the search API refuses pages past ~10,000 results


def cmd_carvana(args):
    """Carvana's search refuses pages past ~10,000 results, so the national inventory is read
    in slices: one per make, and one per make and model year when a make is bigger than that.
    The sum of slice totals is checked against the unfiltered national total."""
    from ..sources.carvana import API, HEADERS, build_payload
    out = outdir(args.date)
    client = PoliteClient(THROTTLE)
    cookie, session = str(uuid.uuid4()), str(uuid.uuid4())
    meta = {"national_total": None, "slices": {}, "dupes": 0}
    seen = set()

    def fetch(filters, page):
        body = build_payload("75201", page, filters, cookie, session)
        body["pagination"]["pageSize"] = 100
        resp = client.post(API, json=body, headers=HEADERS)
        if resp.status_code != 200:
            return None, None
        d = resp.json()
        inv = (d.get("data") or d).get("inventory") or {}
        return inv.get("vehicles") or [], inv.get("pagination") or {}

    def slice_rows(label, filters):
        page, got = 1, 0
        while True:
            vs, pg = fetch(filters, page)
            if vs is None:
                meta["slices"][label] = {**meta["slices"].get(label, {}), "stopped_at_page": page}
                return
            if page == 1:
                meta["slices"][label] = {"total": pg.get("totalMatchedInventory")}
            for v in vs:
                vin = v.get("vin")
                if not vin or vin in seen:
                    meta["dupes"] += 1
                    continue
                seen.add(vin)
                got += 1
                price = v.get("price")
                yield {"src": "carvana", "market": "national", "vin": vin, "year": v.get("year"),
                       "make": v.get("make"), "model": v.get("parentModel") or v.get("model"),
                       "raw_model": v.get("model"), "trim": v.get("trim"),
                       "key": model_key(v.get("make"), v.get("parentModel") or v.get("model")),
                       "price": price.get("total") if isinstance(price, dict) else price,
                       "miles": v.get("mileage"), "pending": v.get("isPurchasePending"),
                       "location": v.get("locationId"), "offering": v.get("offering"),
                       "fulfillment": v.get("fulfillmentType"),
                       "tags": [t.get("tagKey") for t in v.get("vehicleTags") or []]}
            meta["slices"][label]["read"] = got
            if not vs or (pg.get("totalMatchedPages") and page >= pg["totalMatchedPages"]):
                return
            page += 1

    def gen():
        try:
            _, pg = fetch({}, 1)
            meta["national_total"] = (pg or {}).get("totalMatchedInventory")
            for make in CARVANA_MAKES:
                total = 0
                for name in dict.fromkeys([make, make.title(), make.upper()]):
                    f = {"makes": [{"name": name}]}
                    vs, pg = fetch(f, 1)
                    total = (pg or {}).get("totalMatchedInventory") or 0
                    # an unknown make name could be ignored and widen the search: check it
                    if total and vs and any((v.get("make") or "").lower() != make.lower() for v in vs):
                        log.warning("carvana: filter %s returned other makes; skipped", name)
                        total = 0
                        continue
                    if total:
                        break
                if not total:
                    continue
                if total <= CARVANA_WINDOW:
                    yield from slice_rows(make, f)
                else:
                    for y in range(2000, 2028):
                        yield from slice_rows(f"{make} {y}", {**f, "year": {"min": y, "max": y}})
                log.info("carvana %s: %d listed, %d read so far", make, total, len(seen))
        except Blocked as e:
            meta["error"] = str(e)

    n = write_jsonl(out / "carvana.jsonl.gz", gen())
    meta.update({"finished": stamp(), "rows": n})
    (out / "carvana_meta.json").write_text(json.dumps(meta, indent=1))
    log.info("carvana: %d rows of %s national", n, meta["national_total"])


# ---------------------------------------------------------------- Capital One
C1 = "https://www.capitalone.com/cars"


def c1_props(session, url: str) -> dict | None:
    from ..sources.capitalone import _PROPS_RE, _dec
    page, _ = session.open(url, wait_selector="astro-island")
    try:
        content = page.content()
        final = page.url
    finally:
        page.close()
    if final.rstrip("/") != url.rstrip("/"):
        log.warning("capitalone redirected %s -> %s", url, final)
        return None
    for raw in _PROPS_RE.findall(content):
        if "initialListings" not in raw:
            continue
        try:
            return _dec(json.loads(htmllib.unescape(raw)))
        except (json.JSONDecodeError, AttributeError, TypeError):
            continue
    return None


def c1_summary(props: dict) -> dict:
    il = props.get("initialListings") or {}
    f = il.get("filters") or {}
    radius = {o["key"]: o.get("count") for o in (f.get("radiusInMiles") or {}).get("options") or []}
    recent = next((o.get("count") for o in (f.get("shoppingPreferences") or {}).get("options") or []
                   if o.get("key") == "onlyIncludeRecentArrivalVehicles"), None)
    years = {b["label"]: b.get("count") for b in (f.get("year") or {}).get("buckets") or []}
    makes = {o["key"]: o.get("count") for o in (f.get("make") or {}).get("options") or [] if o.get("count")}
    models = {}
    for g in (f.get("model") or {}).get("makeGroups") or []:
        for o in g.get("options") or []:
            if o.get("count"):
                models[o["key"]] = o["count"]
    # daysInInventory of the cars shown, to calibrate what "recent arrival" means
    dii = [x.get("daysInInventory") for x in il.get("listings") or [] if x.get("daysInInventory") is not None]
    return {"count_25mi": (il.get("header") or {}).get("count"), "radius": radius,
            "recent_arrivals_25mi": recent, "years_25mi": years, "makes_25mi": makes,
            "models_25mi": models, "sample_days_in_inventory": dii}


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def cmd_c1makes(args):
    from ..sources.browser import BrowserSession
    out = outdir(args.date)
    session = BrowserSession(THROTTLE)
    res = {}
    try:
        for m in MARKETS:
            if args.markets and m["id"] not in args.markets:
                continue
            city = m["c1_city"]
            props = c1_props(session, f"{C1}/used/in-{city}")
            if not props:
                res[m["id"]] = {"error": "no props"}
                continue
            top = c1_summary(props)
            makes = sorted(top["makes_25mi"].items(), key=lambda kv: -kv[1])[: args.top_makes]
            res[m["id"]] = {"all": top, "makes": {}}
            for make, cnt in makes:
                p = c1_props(session, f"{C1}/used-{slug(make)}/in-{city}")
                res[m["id"]]["makes"][make] = c1_summary(p) if p else {"error": "no props"}
            log.info("c1makes %s done: %d makes", m["id"], len(makes))
            (out / "c1_makes.json").write_text(json.dumps({"finished": stamp(), "markets": res}))
    finally:
        session.close()
    (out / "c1_makes.json").write_text(json.dumps({"finished": stamp(), "markets": res}))


def load_candidates(out: Path) -> list[dict]:
    return json.loads((out / "candidates.json").read_text())["models"]


def cmd_c1models(args):
    from ..sources.browser import BrowserSession
    out = outdir(args.date)
    session = BrowserSession(THROTTLE)
    cands = load_candidates(out)
    res = {}
    try:
        for m in MARKETS:
            if args.markets and m["id"] not in args.markets:
                continue
            res[m["id"]] = {}
            for c in cands:
                if not c.get("c1"):
                    continue
                url = f"{C1}/used-{c['c1']}/in-{m['c1_city']}"
                p = c1_props(session, url)
                s = c1_summary(p) if p else {"error": "no props", "url": url}
                s.pop("makes_25mi", None)
                s.pop("models_25mi", None)
                res[m["id"]][c["key"]] = s
            log.info("c1models %s done", m["id"])
            (out / "c1_models.json").write_text(json.dumps({"finished": stamp(), "markets": res}))
    finally:
        session.close()
    (out / "c1_models.json").write_text(json.dumps({"finished": stamp(), "markets": res}))


# ---------------------------------------------------------------- Driveway
def cmd_driveway(args):
    from ..sources.browser import BrowserSession
    from ..sources.driveway import API_MARK, search_url
    out = outdir(args.date)
    session = BrowserSession(THROTTLE)
    cands = load_candidates(out)
    res = {}
    try:
        for c in cands:
            make, model = c["make"], c.get("driveway_model") or c["model"]
            payloads = session.open_for_json(search_url(make, model, "75201", "TX", 1), API_MARK)
            total, sample = None, []
            for p in payloads:
                em = (p or {}).get("exactMatch") or {}
                total = (em.get("pageInfo") or {}).get("totalItems") or total
                sample = sample or [{"year": v.get("year"), "model": v.get("model"), "state": (v.get("dealership") or {}).get("state"),
                                     "inventoryDate": v.get("inventoryDate")} for v in em.get("results") or []]
            res[c["key"]] = {"make": make, "model": model, "national_used": total,
                             "sample_models": dict(Counter(s["model"] for s in sample))}
            log.info("driveway %s %s: %s", make, model, total)
    finally:
        session.close()
    (out / "driveway_models.json").write_text(json.dumps({"finished": stamp(), "models": res}, indent=1))



# ---------------------------------------------------------------- market screen
# Candidate metros: the largest US auto markets, before any overlap filter.
SCREEN_METROS = [
    ("nyc", "New York", "10001", "new-york-ny"), ("lax", "Los Angeles", "90012", "los-angeles-ca"),
    ("chi", "Chicago", "60601", "chicago-il"), ("dfw", "Dallas-Fort Worth", "75201", "dallas-tx"),
    ("hou", "Houston", "77002", "houston-tx"), ("phl", "Philadelphia", "19103", "philadelphia-pa"),
    ("atl", "Atlanta", "30303", "atlanta-ga"), ("dca", "Washington DC", "20001", "washington-dc"),
    ("mia", "Miami", "33131", "miami-fl"), ("sfo", "SF Bay Area", "94103", "san-francisco-ca"),
    ("bos", "Boston", "02108", "boston-ma"), ("phx", "Phoenix", "85004", "phoenix-az"),
    ("sea", "Seattle", "98101", "seattle-wa"), ("den", "Denver", "80202", "denver-co"),
    ("tpa", "Tampa", "33602", "tampa-fl"), ("orl", "Orlando", "32801", "orlando-fl"),
    ("las", "Las Vegas", "89101", "las-vegas-nv"), ("san", "San Diego", "92101", "san-diego-ca"),
    ("msp", "Minneapolis", "55401", "minneapolis-mn"), ("det", "Detroit", "48226", "detroit-mi"),
]
# Probe models for dealer-group presence: high-volume 2023 models every franchise group stocks.
SCREEN_PROBES = [(2023, "toyota", "camry"), (2023, "toyota", "rav4"), (2023, "honda", "cr-v"),
                 (2023, "ford", "f-150"), (2023, "chevrolet", "silverado-1500"), (2023, "nissan", "rogue")]


def cmd_screen(args):
    """Market screen: for each candidate metro, the size of the used market (every dealer
    within 25 mi, Capital One), CarMax's stock, and how many AutoNation and Lithia cars show up
    on Capital One pages for six high-volume 2023 models (25 mi)."""
    from ..groups import GroupMatcher
    from ..sources.browser import BrowserSession
    from ..sources.capitalone import extract_listings, landing_url
    out = outdir(args.date)
    stores_path = ROOT / "config" / "stores.yaml"
    matcher = GroupMatcher(CFG["dealer_groups"], yaml.safe_load(stores_path.read_text()) if stores_path.exists() else {})
    client = PoliteClient(THROTTLE)
    session = BrowserSession(THROTTLE)
    res = {}
    try:
        for mid, name, zip5, city in SCREEN_METROS:
            r = {"name": name, "zip": zip5, "c1_city": city}
            try:
                params = {"uri": "/cars", "zipCode": zip5, "radius": "radius-50", "shipping": 0,
                          "sort": "price-asc", "skip": 0, "take": 1}
                resp = client.get(CMX + "?" + urlencode(params, safe="/"),
                                  headers={"Referer": "https://www.carmax.com/cars"})
                r["carmax_50mi"] = resp.json().get("totalCount") if "json" in resp.headers.get("content-type", "") else None
            except Exception as e:  # noqa: BLE001
                r["carmax_error"] = str(e)
            p = c1_props(session, f"{C1}/used/in-{city}")
            if p:
                s_ = c1_summary(p)
                r["all_dealers_25mi"] = s_["count_25mi"]
                r["all_dealers_50mi"] = (s_["radius"] or {}).get("50")
            groups, dealers, probe_cars = Counter(), {"AN": set(), "LAD": set()}, 0
            for year, make, model in SCREEN_PROBES:
                for page_no in range(1, args.screen_pages + 1):
                    page, _ = session.open(landing_url(year, make, model, city, page_no),
                                           wait_selector="astro-island, [data-testid='vehicle-image']")
                    try:
                        items, total = extract_listings(page.content())
                    finally:
                        page.close()
                    for it in items:
                        probe_cars += 1
                        g = matcher.match(it.get("dealershipName"))
                        if g in ("AN", "LAD"):
                            groups[g] += 1
                            dealers[g].add(it.get("dealershipName"))
                    if not items or (total and page_no * 21 >= total):
                        break
            r.update({"probe_cars": probe_cars, "an_cars": groups["AN"], "lad_cars": groups["LAD"],
                      "an_dealers": sorted(d for d in dealers["AN"] if d), "lad_dealers": sorted(d for d in dealers["LAD"] if d)})
            res[mid] = r
            log.info("screen %s: %s", mid, {k: v for k, v in r.items() if not k.endswith("dealers")})
            (out / "market_screen.json").write_text(json.dumps({"finished": None, "metros": res}, indent=1))
    finally:
        session.close()
    (out / "market_screen.json").write_text(json.dumps({"finished": stamp(), "probes": SCREEN_PROBES, "metros": res}, indent=1))


# ---------------------------------------------------------------- candidates
def read_jsonl(path: Path):
    if not path.exists():
        return
    with gzip.open(path, "rt") as f:
        for line in f:
            yield json.loads(line)


def cmd_candidates(args):
    """Top models by each source's share of inventory, unioned with the published lists,
    so the published lists can only add candidates, never rank them."""
    out = outdir(args.date)
    shares: dict[str, list[float]] = {}
    names: dict[str, tuple[str, str]] = {}
    c1slug: dict[str, str] = {}

    def add(counter: Counter, label: str):
        tot = sum(counter.values()) or 1
        for k, v in counter.items():
            shares.setdefault(k, []).append(v / tot)

    for src in ("carmax", "carvana"):
        cnt = Counter()
        for r in read_jsonl(out / f"{src}.jsonl.gz"):
            if r.get("key"):
                cnt[r["key"]] += 1
                names.setdefault(r["key"], (r["make"], r["model"]))
        if cnt:
            add(cnt, src)
    c1 = out / "c1_makes.json"
    if c1.exists():
        cnt = Counter()
        for mk in json.loads(c1.read_text())["markets"].values():
            for make, s in (mk.get("makes") or {}).items():
                for k, v in (s.get("models_25mi") or {}).items():
                    mk_, mdl = k.split("~", 1)
                    key = model_key(mk_, mdl)
                    cnt[key] += v
                    names.setdefault(key, (mk_, mdl))
                    # the page slug of the most common raw name for this key
                    c1slug.setdefault(key, f"{slug(mk_)}-{slug(mdl)}")
        add(cnt, "c1")
    for raw in PUBLISHED:
        mk_, mdl = raw.split("|")
        names.setdefault(model_key(mk_, mdl), (mk_, mdl))
    ranked = sorted(shares.items(), key=lambda kv: -sum(kv[1]) / 3)[: args.top]
    keys = [k for k, _ in ranked]
    for raw in PUBLISHED:
        k = model_key(*raw.split("|"))
        if k not in keys:
            keys.append(k)
    models = []
    for k in keys:
        mk_, mdl = names.get(k, k.split("|"))
        if k in DRIVEWAY_NAMES:
            mk_, mdl = DRIVEWAY_NAMES[k]
        models.append({"key": k, "make": mk_, "model": mdl,
                       "c1": c1slug.get(k) or f"{slug(mk_)}-{slug(mdl)}"})
    (out / "candidates.json").write_text(json.dumps({"built": stamp(), "models": models}, indent=1))
    log.info("candidates: %d", len(models))


# Names Driveway's search understands, where the first-seen spelling differs.
DRIVEWAY_NAMES = {"ford|f150": ("Ford", "F-150"), "chevrolet|silverado1500": ("Chevrolet", "Silverado 1500"),
                  "ram|1500": ("Ram", "1500"), "gmc|sierra1500": ("GMC", "Sierra 1500")}


# Published top-20 (iSeeCars 2025, 1-5-year-old used sales) and the current target list.
# They only ADD candidates so that each gets measured; the ranking is from scraped counts.
PUBLISHED = [
    "Ford|F-150", "Chevrolet|Silverado 1500", "Ram|1500", "Chevrolet|Equinox", "Nissan|Rogue",
    "Toyota|Camry", "Ford|Explorer", "Chevrolet|Malibu", "Toyota|Corolla", "Toyota|Tacoma",
    "Toyota|RAV4", "GMC|Sierra 1500", "Nissan|Altima", "Honda|Civic", "Honda|CR-V",
    "Jeep|Grand Cherokee", "Hyundai|Tucson", "Ford|Escape", "Ford|Edge", "Toyota|Highlander",
]


def main(argv=None):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(prog="uct.census.collect")
    ap.add_argument("step", choices=["carmax", "carvana", "c1makes", "c1models", "driveway", "candidates", "screen"])
    ap.add_argument("--screen-pages", type=int, default=4)
    ap.add_argument("--date", help="output folder date (default: today UTC)")
    ap.add_argument("--markets", type=lambda s: [x for x in s.split(",") if x], default=None)
    ap.add_argument("--top-makes", type=int, default=20)
    ap.add_argument("--top", type=int, default=30)
    args = ap.parse_args(argv)
    {"carmax": cmd_carmax, "carvana": cmd_carvana, "c1makes": cmd_c1makes, "c1models": cmd_c1models,
     "driveway": cmd_driveway, "candidates": cmd_candidates, "screen": cmd_screen}[args.step](args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
