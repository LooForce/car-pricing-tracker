"""SQLite storage. VIN is the key for the car; every daily sighting is its own snapshot row."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .models import Listing, trim_key

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS markets (
    market_id TEXT PRIMARY KEY,
    name      TEXT NOT NULL,
    zip       TEXT NOT NULL,
    radius_mi INTEGER NOT NULL,
    state     TEXT
);

CREATE TABLE IF NOT EXISTS target_models (
    make  TEXT NOT NULL,
    model TEXT NOT NULL,
    year  INTEGER NOT NULL,
    popularity_source TEXT,
    PRIMARY KEY (make, model, year)
);

-- One row per VIN. Decoded fields come from NHTSA vPIC; listed_* from the first source seen.
CREATE TABLE IF NOT EXISTS vehicles (
    vin            TEXT PRIMARY KEY,
    year           INTEGER,
    make           TEXT,
    model          TEXT,
    trim           TEXT,
    series         TEXT,
    body_class     TEXT,
    drive_type     TEXT,
    engine_cyl     TEXT,
    engine_l       TEXT,
    fuel_type      TEXT,
    listed_make    TEXT,
    listed_model   TEXT,
    listed_trim    TEXT,
    trim_key       TEXT,
    decoded_at     TEXT,
    decode_error   TEXT
);

CREATE TABLE IF NOT EXISTS stores (
    store_id     TEXT PRIMARY KEY,   -- source:normalized name:zip
    dealer_group TEXT,               -- KMX | AN | LAD | CVNA | NULL for other dealers
    name         TEXT,
    city         TEXT,
    state        TEXT,
    zip          TEXT,
    market_id    TEXT
);

-- One row per VIN per dealer group. The same car seen on Cars.com and on the group's own
-- site is one listing with two sources. Cars at unaffiliated dealers are keyed by store.
CREATE TABLE IF NOT EXISTS listings (
    listing_id        INTEGER PRIMARY KEY,
    vin               TEXT NOT NULL REFERENCES vehicles(vin),
    store_id          TEXT NOT NULL REFERENCES stores(store_id),
    listing_key       TEXT NOT NULL,      -- dealer group (same car across sources) or store
    dealer_group      TEXT,
    market_id         TEXT,
    sources           TEXT NOT NULL,      -- comma-separated sources that have shown it
    source_listing_id TEXT,
    url               TEXT,
    first_seen        TEXT NOT NULL,
    last_seen         TEXT NOT NULL,
    UNIQUE (vin, listing_key)
);

CREATE TABLE IF NOT EXISTS scrape_runs (
    run_id      INTEGER PRIMARY KEY,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    source      TEXT NOT NULL,
    searches    INTEGER DEFAULT 0,
    rows        INTEGER DEFAULT 0,
    errors      INTEGER DEFAULT 0,
    notes       TEXT
);

-- One row per listing per run per source. Prices are never overwritten.
CREATE TABLE IF NOT EXISTS price_snapshots (
    listing_id     INTEGER NOT NULL REFERENCES listings(listing_id),
    run_id         INTEGER NOT NULL REFERENCES scrape_runs(run_id),
    source         TEXT NOT NULL,
    scraped_at     TEXT NOT NULL,
    scrape_date    TEXT NOT NULL,
    price          INTEGER,
    original_price INTEGER,
    mileage        INTEGER,
    fees           INTEGER,
    distance_mi    REAL,
    flags          TEXT,
    location_id    TEXT,               -- Carvana site where the car sits
    PRIMARY KEY (listing_id, run_id, source)
);

-- Driving miles from each market's ZIP to each Carvana site (uct carvana-locations).
CREATE TABLE IF NOT EXISTS carvana_locations (
    location_id   TEXT NOT NULL,
    market_id     TEXT NOT NULL,
    driving_miles INTEGER NOT NULL,
    checked_at    TEXT NOT NULL,
    PRIMARY KEY (location_id, market_id)
);

CREATE INDEX IF NOT EXISTS ix_snap_date ON price_snapshots(scrape_date);
CREATE INDEX IF NOT EXISTS ix_listing_vin ON listings(vin);
"""


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _migrate(conn: sqlite3.Connection) -> None:
    """Add columns introduced after a database was first created."""
    if "state" not in {r[1] for r in conn.execute("PRAGMA table_info(markets)")}:
        conn.execute("ALTER TABLE markets ADD COLUMN state TEXT")
    if "location_id" not in {r[1] for r in conn.execute("PRAGMA table_info(price_snapshots)")}:
        conn.execute("ALTER TABLE price_snapshots ADD COLUMN location_id TEXT")
    cols = {r[1] for r in conn.execute("PRAGMA table_info(vehicles)")}
    if "trim_key" not in cols:
        conn.execute("ALTER TABLE vehicles ADD COLUMN trim_key TEXT")
        for vin_, t in conn.execute("SELECT vin, listed_trim FROM vehicles").fetchall():
            conn.execute("UPDATE vehicles SET trim_key=? WHERE vin=?", (trim_key(t), vin_))
        conn.commit()


def connect(path: str | Path) -> sqlite3.Connection:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    _migrate(conn)
    views = Path(__file__).with_name("views.sql")
    if views.exists():
        conn.executescript(views.read_text())
    return conn


def seed_targets(conn: sqlite3.Connection, cfg: dict) -> None:
    # Markets dropped from the config leave this table (their listings and snapshots stay,
    # with their market_id, as history); otherwise Carvana would still be spread into them.
    ids = [m["id"] for m in cfg["markets"]]
    conn.execute(f"DELETE FROM markets WHERE market_id NOT IN ({','.join('?' * len(ids))})", ids)
    for m in cfg["markets"]:
        conn.execute(
            "INSERT OR REPLACE INTO markets (market_id, name, zip, radius_mi, state) VALUES (?,?,?,?,?)",
            (m["id"], m["name"], m["zip"], m["radius_mi"], m.get("state")),
        )
    conn.execute("DELETE FROM target_models")  # the config is the only source of scope
    for m in cfg["models"]:
        for y in cfg["years"]:
            conn.execute(
                "INSERT OR REPLACE INTO target_models VALUES (?,?,?,?)",
                (m["make"], m["model"], y, cfg.get("popularity_source")),
            )
    apply_city_markets(conn, cfg)
    conn.commit()


def apply_city_markets(conn: sqlite3.Connection, cfg: dict) -> None:
    """Place Driveway dealers in markets by city ("Sanford, FL": orl in targets.yaml)."""
    mapping = cfg.get("driveway_city_markets") or {}
    # Fill in dealers first seen before their vehicle page was looked up.
    from .sources.driveway import DealerDirectory
    for did, info in DealerDirectory().data.items():
        conn.execute("UPDATE stores SET name=?, city=?, state=? WHERE store_id=?",
                     (info["name"], info["city"], info["state"], f"driveway:{did}"))
    conn.execute("UPDATE stores SET market_id=NULL WHERE store_id LIKE 'driveway:%'")
    for place, market_id in mapping.items():
        city, state = [x.strip() for x in place.rsplit(",", 1)]
        conn.execute(
            "UPDATE stores SET market_id=? WHERE store_id LIKE 'driveway:%' AND lower(city)=lower(?) AND state=?",
            (market_id, city, state))
    conn.execute(
        """UPDATE listings SET market_id=(SELECT market_id FROM stores s WHERE s.store_id=listings.store_id)
           WHERE store_id LIKE 'driveway:%'""")


def save_carvana_locations(conn, market_id: str, miles: dict[str, int], checked_at: str) -> None:
    for loc, m in miles.items():
        conn.execute(
            """INSERT INTO carvana_locations (location_id, market_id, driving_miles, checked_at)
               VALUES (?,?,?,?) ON CONFLICT(location_id, market_id) DO UPDATE SET
                 driving_miles=MIN(driving_miles, excluded.driving_miles), checked_at=excluded.checked_at""",
            (loc, market_id, m, checked_at))
    conn.commit()


def start_run(conn: sqlite3.Connection, source: str) -> int:
    cur = conn.execute(
        "INSERT INTO scrape_runs (started_at, source) VALUES (?, ?)", (utcnow(), source)
    )
    conn.commit()
    return cur.lastrowid


def finish_run(conn, run_id: int, searches: int, rows: int, errors: int, notes: str = "") -> None:
    conn.execute(
        "UPDATE scrape_runs SET finished_at=?, searches=?, rows=?, errors=?, notes=? WHERE run_id=?",
        (utcnow(), searches, rows, errors, notes, run_id),
    )
    conn.commit()


def _store_id(lst: Listing) -> str:
    name = (lst.store_name or lst.dealer_group or lst.source).strip().lower()
    if lst.source == "carvana":  # one national inventory; delivery market is what varies
        return "carvana:national"
    if lst.source == "driveway":
        if lst.store_zip:  # Driveway dealer id
            return f"driveway:{lst.store_zip}"
        return f"driveway:{(lst.store_name or '').lower()}:{lst.store_state or ''}"
    return f"{name}:{lst.store_zip or ''}"


def save_listing(conn: sqlite3.Connection, lst: Listing, run_id: int, scraped_at: str) -> int:
    """Upsert vehicle, store and listing, then add this run's price snapshot."""
    conn.execute(
        """INSERT INTO vehicles (vin, year, listed_make, listed_model, listed_trim, trim_key)
           VALUES (?,?,?,?,?,?) ON CONFLICT(vin) DO UPDATE SET
             trim_key = COALESCE(NULLIF(vehicles.trim_key, ''), excluded.trim_key)""",
        (lst.vin, lst.year, lst.make, lst.model, lst.trim, trim_key(lst.trim)),
    )
    store_id = _store_id(lst)
    conn.execute(
        """INSERT INTO stores (store_id, dealer_group, name, city, state, zip, market_id)
           VALUES (?,?,?,?,?,?,?)
           ON CONFLICT(store_id) DO UPDATE SET
             dealer_group = COALESCE(stores.dealer_group, excluded.dealer_group)""",
        (store_id, lst.dealer_group, lst.store_name, lst.store_city, lst.store_state,
         lst.store_zip, None if lst.source in ("carvana", "driveway") else lst.market_id),
    )
    key = lst.dealer_group or store_id
    row = conn.execute(
        "SELECT listing_id, sources FROM listings WHERE vin=? AND listing_key=?",
        (lst.vin, key),
    ).fetchone()
    if row is None:
        cur = conn.execute(
            """INSERT INTO listings (vin, store_id, listing_key, dealer_group, market_id, sources,
                 source_listing_id, url, first_seen, last_seen)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (lst.vin, store_id, key, lst.dealer_group, lst.market_id, lst.source,
             lst.source_listing_id, lst.url, scraped_at, scraped_at),
        )
        listing_id = cur.lastrowid
    else:
        listing_id = row["listing_id"]
        sources = set(row["sources"].split(",")) | {lst.source}
        conn.execute(
            "UPDATE listings SET last_seen=?, sources=? WHERE listing_id=?",
            (scraped_at, ",".join(sorted(sources)), listing_id),
        )
    if lst.source == "driveway":  # the dealer may be newly identified: latest sighting wins
        conn.execute(
            "UPDATE listings SET store_id=?, market_id=? WHERE listing_id=?",
            (store_id, lst.market_id, listing_id),
        )
    conn.execute(
        """INSERT OR REPLACE INTO price_snapshots
           (listing_id, run_id, source, scraped_at, scrape_date, price, original_price,
            mileage, fees, distance_mi, flags, location_id)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (listing_id, run_id, lst.source, scraped_at, scraped_at[:10], lst.price,
         lst.original_price, lst.mileage, lst.fees, lst.distance_mi,
         ",".join(lst.flags) or None, lst.location_id),
    )
    return listing_id


def vins_to_decode(conn: sqlite3.Connection, limit: int = 5000) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT vin, year FROM vehicles WHERE decoded_at IS NULL LIMIT ?", (limit,)
    ).fetchall()


def save_decode(conn: sqlite3.Connection, vin: str, d: dict) -> None:
    conn.execute(
        """UPDATE vehicles SET year=COALESCE(?, year), make=?, model=?, trim=?, series=?,
             body_class=?, drive_type=?, engine_cyl=?, engine_l=?, fuel_type=?,
             decoded_at=?, decode_error=? WHERE vin=?""",
        (d.get("year"), d.get("make"), d.get("model"), d.get("trim"), d.get("series"),
         d.get("body_class"), d.get("drive_type"), d.get("engine_cyl"), d.get("engine_l"),
         d.get("fuel_type"), utcnow(), d.get("error"), vin),
    )


def dump_raw(raw_dir: Path, source: str, key: str, payload) -> None:
    """Keep each raw response so a parser fix can be replayed without re-scraping."""
    day = utcnow()[:10]
    out = raw_dir / day / source
    out.mkdir(parents=True, exist_ok=True)
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in key)[:120]
    (out / f"{safe}.json").write_text(json.dumps(payload, default=str))
