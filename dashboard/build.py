"""Build the pricing dashboard: one self-contained HTML file from data/pricing.db.

    python dashboard/build.py                      # writes reports/dashboard.html
    python dashboard/build.py --db x.db --out y.html

The database is copied to a temp file first, because opening it through uct.db
creates views and runs migrations, and the dashboard should never write to it.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from uct import db  # noqa: E402

# Models shown in the dashboard: the 10 target nameplates as NHTSA decodes them, plus the
# nothing else.
MODELS = {("Ford", "F-150"), ("Chevrolet", "Silverado"), ("Toyota", "RAV4"), ("Honda", "CR-V"),
          ("Toyota", "Camry"), ("Honda", "Civic"), ("Toyota", "Corolla"), ("Nissan", "Rogue"),
          ("Jeep", "Grand Cherokee"), ("Ram", "1500")}
# Name variants of a target nameplate are folded into it (mostly VINs not decoded yet, which
# carry the listing's own model name). Trim still separates Civic Si and Type R in comparisons.
# Hybrids, plug-ins and Grand Cherokee L (only Carvana's search returns it) stay out.
FOLD = {"Silverado 1500": "Silverado", "Silverado 1500 Crew Cab": "Silverado",
        "Silverado 1500 Double Cab": "Silverado", "Silverado 1500 Regular Cab": "Silverado",
        "Silverado 1500 LD Double Cab": "Silverado", "Silverado LD": "Silverado",
        "F150": "F-150", "F150 SuperCrew Cab": "F-150", "F150 Super Cab": "F-150",
        "F150 Regular Cab": "F-150", "Civic Si": "Civic", "Civic Type R": "Civic"}


RAM = {"1500", "Ram 1500", "1500 Crew Cab", "1500 Quad Cab"}  # 1500 Classic is left out


def fold(model, make=None):
    if make and make.lower().startswith("ram") and model in RAM:
        return "1500"  # shown as "Ram 1500"
    return FOLD.get(model, model)


def mk(make):
    return "Ram" if make and make.upper() == "RAM" else make

COLS = ["id", "dealer", "market", "store", "state", "year", "make", "model", "trim", "drive",
        "mileage", "band", "price", "fees", "all_in", "first_seen", "last_seen", "vin", "url"]


def load(db_path: Path) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "pricing.db"
        shutil.copy(db_path, copy)
        conn = db.connect(copy)
        conn.row_factory = None
        rows = conn.execute("""
            SELECT v.listing_id, v.dealer_group, v.market_id, v.store_name, v.store_state,
                   v.year, v.make, v.model, v.trim_key, v.drive_type,
                   v.mileage, v.mileage_band, v.price, v.fees, v.all_in_price,
                   DATE(v.first_seen, '-8 hours'), DATE(v.last_seen, '-8 hours'), v.vin, l.url
            FROM v_latest v JOIN listings l USING (listing_id)
            WHERE v.dealer_group IS NOT NULL
            ORDER BY v.make, v.model, v.year, v.price""").fetchall()
        # Which markets each listing competes in (Carvana ships to all of them;
        # national sources are placed by store state).
        pairs: dict[int, list[str]] = {}
        for lid, mid in conn.execute(
                "SELECT DISTINCT listing_id, market_id FROM v_latest_by_market ORDER BY 1, 2"):
            pairs.setdefault(lid, []).append(mid)
        # Keep only cars that compete in one of the 10 markets (drops Driveway cars at dealers
        # outside them; Carvana is in every market).
        rows = [r[:6] + (mk(r[6]), fold(r[7], r[6])) + r[8:] for r in rows]
        rows = [r for r in rows if r[0] in pairs and (r[6], r[7]) in MODELS]
        markets = dict(conn.execute("SELECT market_id, name FROM markets ORDER BY name"))
        years = {y for (y,) in conn.execute("SELECT DISTINCT year FROM target_models")}
        updated = conn.execute("SELECT MAX(scraped_at) FROM price_snapshots").fetchone()[0]
        # Daily price history for current listings seen on 2+ days. Days are US Pacific dates,
        # because one evening run crosses midnight UTC and scrape_date (UTC) would split or merge runs.: {id: [[date_index, price], ...]}
        ids = {r[0] for r in rows}
        dates = [d for (d,) in conn.execute(
            "SELECT DISTINCT DATE(scraped_at, '-8 hours') FROM price_snapshots ORDER BY 1")]
        di = {d: i for i, d in enumerate(dates)}
        hist: dict[int, list] = {}
        for lid, d, price in conn.execute("""
                SELECT listing_id, DATE(scraped_at, '-8 hours'), MIN(price) FROM price_snapshots
                WHERE price IS NOT NULL GROUP BY 1, 2 ORDER BY 1, 2"""):
            if lid in ids:
                hist.setdefault(lid, []).append([di[d], price])
        hist = {k: v for k, v in hist.items() if len(v) > 1}
        # Inventory flow: every listing ever seen (sold ones too), with its first and last
        # scrape day. Carvana is national, so it gets no market; cars of other dealers outside the
        # 10 markets are left out.
        flow = []
        for lid, dealer, mkts, make, model, year, f, l in conn.execute("""
                SELECT l.listing_id, l.dealer_group,
                       COALESCE(l.market_id, st.market_id),
                       COALESCE(v.make, v.listed_make), COALESCE(v.model, v.listed_model), v.year,
                       DATE(l.first_seen, '-8 hours'), DATE(l.last_seen, '-8 hours')
                FROM listings l JOIN stores st USING (store_id) JOIN vehicles v USING (vin)
                WHERE l.dealer_group IS NOT NULL"""):
            model, make = fold(model, make), mk(make)
            ms = [m for m in (mkts or "").split(",") if m in markets]  # only configured markets
            if f in di and l in di and (ms or dealer == "CVNA") and (make, model) in MODELS and year in years:
                flow.append([dealer, [] if dealer == "CVNA" else ms, f"{make} {model}", year, di[f], di[l]])
        # Every in-market listing ever seen, with its daily prices, for price series over time.
        allp: dict[int, list] = {}
        for lid, d, price in conn.execute("""
                SELECT listing_id, DATE(scraped_at, '-8 hours'), MIN(price) FROM price_snapshots
                WHERE price IS NOT NULL GROUP BY 1, 2 ORDER BY 1, 2"""):
            allp.setdefault(lid, []).append([di[d], price])
        ts, ts_ids = [], []
        for lid, dealer, mkts, year, make, model, trim, drive, miles in conn.execute("""
                SELECT l.listing_id, l.dealer_group, COALESCE(l.market_id, st.market_id), v.year,
                       COALESCE(v.make, v.listed_make), COALESCE(v.model, v.listed_model),
                       COALESCE(NULLIF(v.trim_key, ''), LOWER(TRIM(COALESCE(v.trim, '')))),
                       CASE WHEN v.drive_type IS NULL OR v.drive_type = '' THEN ''
                            WHEN v.drive_type LIKE '%4WD%' OR v.drive_type LIKE '%AWD%'
                              OR v.drive_type LIKE '%4x4%' THEN '4wd/awd' ELSE '2wd' END,
                       (SELECT s.mileage FROM price_snapshots s WHERE s.listing_id = l.listing_id
                        AND s.mileage IS NOT NULL ORDER BY s.scraped_at DESC LIMIT 1)
                FROM listings l JOIN stores st USING (store_id) JOIN vehicles v USING (vin)
                WHERE l.dealer_group IS NOT NULL"""):
            model, make = fold(model, make), mk(make)
            ms = ",".join(m for m in (mkts or "").split(",") if m in markets)
            if (ms or dealer == "CVNA") and lid in allp and (make, model) in MODELS and year in years:
                ts.append([dealer, "" if dealer == "CVNA" else ms, year, make, model, trim, drive, miles, allp[lid]])
                ts_ids.append(lid)
        # Local Carvana: the metros each Carvana car is physically near (its Carvana site within
        # the market radius). cl: current listings; ts entries get the same from each car's
        # latest known site.
        cl: dict[int, list[str]] = {}
        near: dict[str, list[str]] = {}
        try:
            for lid, mid in conn.execute(
                    "SELECT DISTINCT listing_id, local_market_id FROM v_carvana_local ORDER BY 1, 2"):
                if mid in markets:
                    cl.setdefault(lid, []).append(mid)
            for loc, mid in conn.execute("""
                    SELECT cl.location_id, cl.market_id FROM carvana_locations cl
                    JOIN markets m ON m.market_id = cl.market_id AND cl.driving_miles <= m.radius_mi"""):
                near.setdefault(str(loc), []).append(mid)
            locs = dict(conn.execute("""
                    SELECT listing_id, location_id FROM price_snapshots s
                    WHERE location_id IS NOT NULL AND source = 'carvana'
                      AND scraped_at = (SELECT MAX(scraped_at) FROM price_snapshots t
                                        WHERE t.listing_id = s.listing_id AND t.location_id IS NOT NULL)"""))
            for x, lid in zip(ts, ts_ids):
                if x[0] == "CVNA":
                    x.append(",".join(near.get(str(locs.get(lid)), [])))
        except Exception as e:  # older db without location columns
            print("no local Carvana data:", e)
        conn.close()
    return {"cl": cl, "ts": ts, "cols": COLS, "rows": rows, "mk": pairs, "markets": markets, "dates": dates, "hist": hist, "flow": flow,
            "updated": updated, "built": datetime.now(timezone.utc).isoformat(timespec="minutes")}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=ROOT / "data" / "pricing.db", type=Path)
    ap.add_argument("--out", default=ROOT / "reports" / "dashboard.html", type=Path)
    a = ap.parse_args()
    data = load(a.db)
    data["map"] = json.loads(Path(__file__).with_name("us_map.json").read_text())
    blob = json.dumps(data, separators=(",", ":")).replace("<", "\\u003c")
    html = (Path(__file__).with_name("template.html").read_text()
            .replace("/*__DATA__*/null", blob))
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text(html)
    print(f"wrote {a.out} ({len(data['rows'])} listings, {a.out.stat().st_size/1e6:.1f} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
