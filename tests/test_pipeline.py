"""Offline tests on hand-made payloads shaped like each source's public responses."""
import json
from pathlib import Path

from uct import db, report
from uct.extract import jsonld_blocks, walk_vehicles
from uct.groups import GroupMatcher
from uct.models import _TRANSLIT, _WEIGHTS, Listing, to_int, vin_checksum_ok
from uct.sources.browser import parse_carscom_card
from uct.sources.carmax import facets_match, parse_item
from uct.sources.carvana import parse_vehicle, unwrap
from uct.vin import parse_vpic_row


def make_vin(prefix16: str) -> str:
    """Build a checksum-valid VIN from 16 chars (position 9 is computed)."""
    body = prefix16[:8] + "0" + prefix16[8:]
    total = sum(_TRANSLIT[c] * w for c, w in zip(body, _WEIGHTS))
    check = total % 11
    return body[:8] + ("X" if check == 10 else str(check)) + body[9:]


VIN_A = make_vin("2HGFE2F5NH500001")
VIN_B = make_vin("2HGFE2F5NH500002")
VIN_C = make_vin("2HGFE2F5NH500003")


def test_vin_checksum():
    assert vin_checksum_ok("1HGCM82633A004352")
    assert not vin_checksum_ok("1HGCM82643A004352")
    assert vin_checksum_ok(VIN_A)


def test_to_int():
    assert to_int("$24,998") == 24998
    assert to_int(15998.0) == 15998
    assert to_int(None) is None and to_int("call") is None


def test_listing_flags_bad_vin_and_missing_price():
    assert Listing("x", "NOTAVIN", 1, 1).finalize() is None
    lst = Listing("x", VIN_A.lower(), None, 1000).finalize()
    assert lst.vin == VIN_A and "no_price" in lst.flags


def test_carmax_parse_and_facets():
    item = {"stockNumber": 27001234, "vin": VIN_A, "basePrice": 23998.0, "mileage": 31000,
            "year": 2022, "make": "Honda", "model": "Civic", "trim": "EX", "storeName": "Plano",
            "storeCity": "Plano", "stateAbbreviation": "TX", "distance": 18.2}
    lst = parse_item(item, "dfw")
    assert (lst.price, lst.dealer_group, lst.url) == (23998, "KMX", "https://www.carmax.com/car/27001234")
    ok = {"selectedFacets": [{"category": "make", "value": "honda"}, {"category": "model", "value": "civic"}]}
    widened = {"selectedFacets": [{"category": "make", "value": "honda"}]}
    assert facets_match(ok, "honda", "civic") and not facets_match(widened, "honda", "civic")


def test_carvana_parse():
    payload = {"inventory": {"pagination": {"totalMatchedPages": 1}, "vehicles": [
        {"vehicleId": 3456789, "vin": VIN_B, "year": 2022, "make": "Honda", "model": "Civic",
         "trim": "EX", "mileage": 28000, "price": {"total": 24590, "transportCost": 490}}]}}
    lst = parse_vehicle(unwrap(payload)["vehicles"][0])
    assert (lst.price, lst.fees, lst.dealer_group) == (24590, 490, "CVNA")


def test_carscom_card_and_group_match():
    matcher = GroupMatcher({"AN": {"name_contains": ["autonation"]}, "LAD": {"name_contains": ["lithia"]}},
                           {"LAD": ["Hyundai of Plano"]})
    card = {"listing_id": "abc-1", "dealer_name": "AutoNation Honda Dallas",
            "details": json.dumps({"vin": VIN_C, "price": 22995, "mileage": 30500, "year": 2022,
                                   "make": "Honda", "model": "Civic", "trim": "EX",
                                   "stockType": "used", "seller": {"zip": "75231"}})}
    lst = parse_carscom_card(card, matcher, "dfw")
    assert (lst.dealer_group, lst.store_zip, lst.price) == ("AN", "75231", 22995)
    assert matcher.match("Hyundai of Plano") == "LAD"
    assert matcher.match("Joe's Autos") is None


def test_generic_extract_from_jsonld():
    html = ('<script type="application/ld+json">{"@type":"Car","vehicleIdentificationNumber":"%s",'
            '"mileageFromOdometer":{"value":41000},"brand":{"name":"Toyota"},"model":"RAV4",'
            '"vehicleModelDate":"2021","offers":{"price":"26,500","seller":{"name":"Driveway Dallas",'
            '"address":{"postalCode":"75201"}}}}</script>' % VIN_A)
    found = list(walk_vehicles(jsonld_blocks(html)))
    assert found[0]["price"] == 26500 and found[0]["mileage"] == 41000
    assert found[0]["make"] == "Toyota" and found[0]["seller_zip"] == "75201"


def test_vpic_parse():
    d = parse_vpic_row({"VIN": VIN_A, "ModelYear": "2022", "Make": "HONDA", "Model": "Civic",
                        "Trim": "EX", "DriveType": "FWD/Front-Wheel Drive", "ErrorCode": "0"})
    assert d["make"] == "Honda" and d["year"] == 2022 and d["error"] is None


def _listing(source, vin, price, group, store, miles=30000, market="dfw", fees=None):
    return Listing(source, vin, price, miles, 2022, "Honda", "Civic", "EX", dealer_group=group,
                   store_name=store, store_zip="75201", market_id=market, fees=fees).finalize()


def test_db_dedupe_and_reports(tmp_path: Path):
    conn = db.connect(tmp_path / "t.db")
    db.seed_targets(conn, {"markets": [{"id": "dfw", "name": "DFW", "zip": "75201", "radius_mi": 50}],
                           "models": [{"make": "Honda", "model": "Civic"}], "years": [2022]})
    run = db.start_run(conn, "test")
    t = "2026-12-13T10:00:00+00:00"
    db.save_listing(conn, _listing("carscom", VIN_C, 22995, "AN", "AutoNation Honda Dallas"), run, t)
    # Same car on AutoNation's own site under a different store label: must be one listing.
    db.save_listing(conn, _listing("autonation", VIN_C, 22995, "AN", "AutoNation Honda"), run, t)
    db.save_listing(conn, _listing("carmax", VIN_A, 23998, "KMX", "Plano"), run, t)
    db.save_listing(conn, _listing("carvana", VIN_B, 24590, "CVNA", "Carvana", market=None, fees=490), run, t)
    conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM listings").fetchone()[0] == 3
    srcs = conn.execute("SELECT sources FROM listings WHERE vin=?", (VIN_C,)).fetchone()[0]
    assert srcs == "autonation,carscom"

    # A price cut the next day shows up in history.
    run2 = db.start_run(conn, "test")
    db.save_listing(conn, _listing("carmax", VIN_A, 22998, "KMX", "Plano"), run2, "2026-12-14T10:00:00+00:00")
    conn.commit()
    cuts = {r["dealer_group"]: r for r in conn.execute("SELECT * FROM v_price_history")}
    assert cuts["KMX"]["price_cuts"] == 1 and cuts["KMX"]["total_cut"] == 1000

    cells = report.like_for_like(conn)
    assert len(cells) == 1
    c = cells[0]
    assert c["KMX_median_price"] == 22998 and c["CVNA_n"] == 1 and c["AN_n"] == 1
    paths = report.write_reports(conn, tmp_path / "reports")
    assert (tmp_path / "reports" / "summary.md").read_text().startswith("# Pricing summary")
    assert len(paths) == 5


def test_trim_key():
    from uct.models import trim_key
    assert trim_key("LT 5 3/4 ft") == "lt" == trim_key("LT")
    assert trim_key("LT Trail Boss 5 3/4 ft") == "lt trail boss"
    assert trim_key("XLT SuperCrew 4WD") == "xlt"
    assert trim_key("EX-L") == "ex l" and trim_key(None) == ""


def test_driveway_parse_and_city_markets(tmp_path):
    from uct.sources.driveway import parse_vehicle as dw_parse, search_url
    v = {"vehicleId": "87773195", "vin": VIN_A, "price": 23500.0, "priceWithFees": 23681.0,
         "mileage": 31000, "year": 2022, "make": "Honda", "model": "Civic", "trim": "EX",
         "dealership": {"state": "TX"},
         "image": {"spinUrl": "https://spins.spincar.com/lithiahondaofdallas/2hgfe2f5"}}
    lst = dw_parse(v)
    assert (lst.price, lst.fees, lst.store_name, lst.store_state) == (23500, 181, "lithiahondaofdallas", "TX")
    lst = dw_parse(v, {"name": "Lithia Honda of Dallas", "city": "Dallas", "state": "TX"})
    assert (lst.store_name, lst.store_city) == ("Lithia Honda of Dallas", "Dallas")
    assert "filters=" in search_url("Honda", "Civic", "75201", "TX", 2)

    conn = db.connect(tmp_path / "d.db")
    db.seed_targets(conn, {"markets": [{"id": "dfw", "name": "DFW", "zip": "75201", "state": "TX", "radius_mi": 50},
                                       {"id": "atl", "name": "ATL", "zip": "30303", "state": "GA", "radius_mi": 50}],
                           "models": [{"make": "Honda", "model": "Civic"}], "years": [2022]})
    run = db.start_run(conn, "t")
    t = "2026-12-13T10:00:00+00:00"
    db.save_listing(conn, lst, run, t)
    db.save_listing(conn, _listing("carmax", VIN_B, 24000, "KMX", "Plano"), run, t)
    conn.commit()
    rows = conn.execute("SELECT dealer_group, market_id FROM v_latest_by_market ORDER BY 1").fetchall()
    assert [tuple(r) for r in rows] == [("KMX", "dfw")]  # dealer city not mapped to a market yet
    db.apply_city_markets(conn, {"driveway_city_markets": {"Dallas, TX": "dfw"}})
    rows = conn.execute("SELECT dealer_group, market_id FROM v_latest_by_market ORDER BY 1").fetchall()
    assert [tuple(r) for r in rows] == [("KMX", "dfw"), ("LAD", "dfw")]


def test_capitalone_extract_and_parse():
    import html as h
    from uct.sources.capitalone import extract_listings, landing_url, parse_listing
    item = {"vin": [0, VIN_B], "year": [0, "2022"], "make": [0, "Honda"], "model": [0, "Civic"],
            "trim": [0, "EX"], "mileage": [0, 30100], "dealerAdvertisedPrice": [0, 23725],
            "inventoryPrice": [0, 23500], "dealershipName": [0, "Autonation Honda Dallas"],
            "dealershipId": [0, "777"], "city": [0, "Dallas"], "stateCode": [0, "TX"],
            "dealershipDistance": [0, "8.5"]}
    props = {"initialListings": [0, {"listings": [1, [[0, item]]], "header": [0, {"count": [0, 70]}]}]}
    page = '<astro-island props="%s"></astro-island>' % h.escape(json.dumps(props))
    items, total = extract_listings(page)
    assert total == 70 and items[0]["vin"] == VIN_B
    matcher = GroupMatcher({"AN": {"name_contains": ["autonation"]}})
    lst = parse_listing(items[0], matcher, "dfw")
    assert (lst.dealer_group, lst.price, lst.fees, lst.store_state) == ("AN", 23500, 225, "TX")
    assert landing_url(2021, "ford", "f-150", "dallas-tx", 2).endswith("/used-2021-ford-f-150/in-dallas-tx?page=2")


def test_jsonl_roundtrip(tmp_path):
    from dataclasses import asdict
    from uct.run import load
    lst = _listing("capitalone", VIN_C, 22995, "AN", "Autonation Ford Frisco")
    rec = {k: v for k, v in asdict(lst).items() if k != "raw"}
    f = tmp_path / "part.jsonl"
    f.write_text(json.dumps({**rec, "scraped_at": "2026-12-16T10:00:00+00:00"}) + "\n")
    conn = db.connect(tmp_path / "j.db")
    assert load([str(f)], conn) == 1
    assert tuple(conn.execute("SELECT dealer_group, sources FROM listings").fetchone()) == ("AN", "capitalone")


def test_carmax_drops_out_of_state_stores():
    from uct.sources.carmax import in_market
    den = {"id": "den", "state": "CO"}
    co = parse_item({"vin": "1HGCM82633A004352", "basePrice": 20000, "mileage": 1000, "year": 2021,
                     "stateAbbreviation": "CO", "storeName": "Parker"}, "den")
    il = parse_item({"vin": "1HGCM82633A004352", "basePrice": 20000, "mileage": 1000, "year": 2021,
                     "stateAbbreviation": "IL", "storeName": "Tinley Park"}, "den")
    assert in_market(co, den) and not in_market(il, den)


def test_lithia_springs_is_not_lithia():
    m = GroupMatcher({"LAD": {"name_contains": ["lithia", "driveway"], "name_excludes": ["lithia springs"]},
                      "KMX": {"name_contains": ["carmax"]}})
    assert m.match("Lithia Toyota of Odessa") == "LAD"
    assert m.match("Lithia Springs Ford") is None
    assert m.match("CARMAX LITHIA SPRINGS") == "KMX"


def test_driveway_dealer_line_and_id():
    from uct.sources.driveway import dealer_id, parse_dealer_line
    line = '<p data-testid="dealership-line">Shipping from CDJR of Seminole County, Sanford,&nbsp;FL</p>'
    assert parse_dealer_line(line) == {"name": "CDJR of Seminole County", "city": "Sanford", "state": "FL"}
    v = {"image": {"heroUrl": "https://vehicle-images.driveway.com/t_dw_iso/108894/1FTFW4L86TFA64790/x.jpg"}}
    assert dealer_id(v) == "108894"


def test_carmax_multi_state_market():
    from uct.sources.carmax import in_market
    dca = {"id": "dca", "state": "DC", "states": ["DC", "MD", "VA"]}
    va = parse_item({"vin": "1HGCM82633A004352", "basePrice": 20000, "mileage": 1000, "year": 2021,
                     "stateAbbreviation": "VA", "storeName": "Fairfax"}, "dca")
    pa = parse_item({"vin": "1HGCM82633A004352", "basePrice": 20000, "mileage": 1000, "year": 2021,
                     "stateAbbreviation": "PA", "storeName": "York"}, "dca")
    assert in_market(va, dca) and not in_market(pa, dca)


def test_carvana_location_and_local_view(tmp_path):
    v = {"vin": VIN_A, "price": {"total": 25990, "transportCost": 0}, "mileage": 20000, "year": 2023,
         "make": "Honda", "model": "Civic", "trim": "EX", "vehicleId": 1, "locationId": 272, "drivingMiles": 13}
    lst = parse_vehicle(v)
    assert (lst.location_id, lst.distance_mi) == ("272", 13)
    conn = db.connect(tmp_path / "c.db")
    db.seed_targets(conn, {"markets": [{"id": "dfw", "name": "DFW", "zip": "75201", "state": "TX", "radius_mi": 50},
                                       {"id": "hou", "name": "HOU", "zip": "77002", "state": "TX", "radius_mi": 50}],
                           "models": [{"make": "Honda", "model": "Civic"}], "years": [2023]})
    run = db.start_run(conn, "t")
    db.save_listing(conn, lst, run, "2026-12-18T10:00:00+00:00")
    db.save_carvana_locations(conn, "dfw", {"272": 13}, "x")
    db.save_carvana_locations(conn, "hou", {"272": 240}, "x")
    conn.commit()
    rows = conn.execute("SELECT local_market_id, driving_miles FROM v_carvana_local").fetchall()
    assert [tuple(r) for r in rows] == [("dfw", 13)]
