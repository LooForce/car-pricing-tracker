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
        rows = [r for r in rows if r[0] in pairs]
        markets = dict(conn.execute("SELECT market_id, name FROM markets ORDER BY name"))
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
        # scrape day. Carvana is national, so it gets no market; Lithia is placed by store state.
        flow = []
        for lid, dealer, mkts, make, model, year, f, l in conn.execute("""
                SELECT l.listing_id, l.dealer_group,
                       COALESCE(l.market_id, (SELECT GROUP_CONCAT(m.market_id) FROM markets m
                                              WHERE m.state = st.state AND l.dealer_group != 'CVNA')),
                       COALESCE(v.make, v.listed_make), COALESCE(v.model, v.listed_model), v.year,
                       DATE(l.first_seen, '-8 hours'), DATE(l.last_seen, '-8 hours')
                FROM listings l JOIN stores st USING (store_id) JOIN vehicles v USING (vin)
                WHERE l.dealer_group IS NOT NULL"""):
            if f in di and l in di:
                flow.append([dealer, (mkts or "").split(",") if mkts else [], f"{make} {model}", year, di[f], di[l]])
        conn.close()
    return {"cols": COLS, "rows": rows, "mk": pairs, "markets": markets, "dates": dates, "hist": hist, "flow": flow,
            "updated": updated, "built": datetime.now(timezone.utc).isoformat(timespec="minutes")}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=ROOT / "data" / "pricing.db", type=Path)
    ap.add_argument("--out", default=ROOT / "reports" / "dashboard.html", type=Path)
    a = ap.parse_args()
    data = load(a.db)
    blob = json.dumps(data, separators=(",", ":")).replace("<", "\\u003c")
    html = (Path(__file__).with_name("template.html").read_text()
            .replace("/*__DATA__*/null", blob))
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text(html)
    print(f"wrote {a.out} ({len(data['rows'])} listings, {a.out.stat().st_size/1e6:.1f} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
