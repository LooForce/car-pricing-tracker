"""Fetch public stock, economic and filing data to compare with the scraped listing prices.

Sources, all public and free:
- Daily closes: Tiingo's end-of-day API (free key, TIINGO_API_KEY) or Alpha Vantage's
  (free key, ALPHAVANTAGE_API_KEY). Yahoo Finance and Stooq both disallow automated access
  in robots.txt, so they are not used. Without a key, stocks are skipped and the S&P 500
  comes from FRED's SP500 series.
- Economic series: FRED's fredgraph.csv download (no API key needed).
- Quarterly fundamentals: SEC EDGAR XBRL company facts (revenue, gross profit, inventory, shares).

Everything lands in its own SQLite file (data/markets.db), so this job never touches the
scraper's pricing.db and the two can be committed by separate workflows without conflicts.
"""
from __future__ import annotations

import csv
import io
import logging
import os
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

import yaml

import httpx

from .http import PoliteClient

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS equity_prices (
    ticker    TEXT NOT NULL,
    date      TEXT NOT NULL,
    close     REAL,
    adj_close REAL,
    volume    INTEGER,
    source    TEXT,
    PRIMARY KEY (ticker, date)
);
CREATE TABLE IF NOT EXISTS macro_series (
    series_id TEXT NOT NULL,
    date      TEXT NOT NULL,
    value     REAL,
    PRIMARY KEY (series_id, date)
);
CREATE TABLE IF NOT EXISTS fundamentals (
    ticker     TEXT NOT NULL,
    concept    TEXT NOT NULL,   -- revenue, gross_profit, inventory, shares
    period     TEXT NOT NULL,   -- SEC frame, e.g. CY2025Q3 (duration) or CY2025Q3I (instant)
    period_end TEXT,
    value      REAL,
    form       TEXT,
    filed      TEXT,
    PRIMARY KEY (ticker, concept, period)
);
CREATE TABLE IF NOT EXISTS fetch_log (
    fetched_at TEXT NOT NULL,
    source     TEXT NOT NULL,
    key        TEXT NOT NULL,
    rows       INTEGER,
    error      TEXT
);
"""

# XBRL tags tried in order for each concept. Companies switch tags over time (Revenues was
# replaced by RevenueFromContractWithCustomer... after ASC 606), so every tag is read and the
# newest filing wins for each period.
SEC_CONCEPTS = {
    "revenue": ["Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax",
                "SalesRevenueNet", "RevenueFromContractWithCustomerIncludingAssessedTax"],
    "gross_profit": ["GrossProfit"],
    "cost_of_revenue": ["CostOfRevenue", "CostOfGoodsAndServicesSold"],
    "inventory": ["InventoryNet"],
    "operating_income": ["OperatingIncomeLoss"],
}



def connect(path: str | Path) -> sqlite3.Connection:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def load_config(path: str | Path) -> dict:
    return yaml.safe_load(Path(path).read_text())


def _log(conn, source: str, key: str, rows: int, error: str | None = None) -> None:
    conn.execute("INSERT INTO fetch_log VALUES (?,?,?,?,?)",
                 (datetime.now(timezone.utc).isoformat(timespec="seconds"), source, key, rows, error))


# ---------- parsers (pure functions, covered by offline tests) ----------

def parse_tiingo(payload: list) -> list[tuple]:
    """Tiingo /tiingo/daily/<t>/prices JSON -> [(date, close, adj_close, volume)]."""
    out = []
    for r in payload or []:
        if r.get("close") is None:
            continue
        out.append((r["date"][:10], float(r["close"]), float(r.get("adjClose") or r["close"]),
                    int(r["volume"]) if r.get("volume") is not None else None))
    return out


def parse_alphavantage_csv(text: str) -> list[tuple]:
    """Alpha Vantage TIME_SERIES_DAILY csv (timestamp,open,high,low,close,volume), newest
    first -> [(date, close, close, volume)] oldest first. Not split-adjusted."""
    out = []
    for row in csv.DictReader(io.StringIO(text)):
        try:
            c = float(row["close"])
        except (KeyError, TypeError, ValueError):
            continue
        vol = row.get("volume")
        out.append((row["timestamp"], c, c, int(float(vol)) if vol not in (None, "") else None))
    return sorted(out)


def parse_fred_csv(text: str) -> list[tuple]:
    """fredgraph.csv -> [(date, value)]. Missing values ('.') are skipped."""
    rows = list(csv.reader(io.StringIO(text)))
    out = []
    for r in rows[1:]:
        if len(r) < 2:
            continue
        try:
            out.append((r[0], float(r[1])))
        except ValueError:
            continue
    return out


def parse_sec_facts(payload: dict) -> list[tuple]:
    """EDGAR companyfacts JSON -> [(concept, period, period_end, value, form, filed)].

    Only facts with an SEC `frame` are kept: those are the de-duplicated calendar periods
    (CY2025Q3 for a quarter's flow, CY2025Q3I for a balance at quarter end). Shares come from
    dei:EntityCommonStockSharesOutstanding, summed across share classes on each cover date."""
    facts = payload.get("facts") or {}
    gaap = facts.get("us-gaap") or {}
    best: dict[tuple, tuple] = {}
    for concept, tags in SEC_CONCEPTS.items():
        for tag in tags:
            units = (gaap.get(tag) or {}).get("units") or {}
            for fact in units.get("USD", []):
                frame = fact.get("frame")
                if not frame:
                    continue
                is_instant = frame.endswith("I")
                # Flows: keep quarters (CY2025Q3) and full years (CY2024); skip odd frames.
                if not is_instant and "Q" not in frame and len(frame) != 6:
                    continue
                key = (concept, frame)
                row = (concept, frame, fact.get("end"), float(fact["val"]), fact.get("form"), fact.get("filed"))
                if key not in best or (row[5] or "") > (best[key][5] or ""):
                    best[key] = row
    # Shares outstanding: cover-page value, one per class; sum the classes on each date.
    dei = facts.get("dei") or {}
    shares: dict[str, dict] = {}
    for fact in ((dei.get("EntityCommonStockSharesOutstanding") or {}).get("units") or {}).get("shares", []):
        end = fact.get("end")
        acc = fact.get("accn")
        d = shares.setdefault(end, {"accn": acc, "val": 0.0, "form": fact.get("form"), "filed": fact.get("filed")})
        if d["accn"] == acc:
            d["val"] += float(fact["val"])
    for end, d in shares.items():
        best[("shares", end)] = ("shares", end, end, d["val"], d["form"], d["filed"])
    return sorted(best.values(), key=lambda r: (r[0], r[2] or ""))


# ---------- fetchers ----------

def fetch_equity(client: PoliteClient, ticker: str, start: str) -> tuple[list[tuple], str]:
    """Official keyed APIs, meant for programmatic use, so robots.txt (written for crawlers
    of the websites) is not consulted for them."""
    if os.environ.get("TIINGO_API_KEY"):
        r = client.get(f"https://api.tiingo.com/tiingo/daily/{ticker.lower()}/prices",
                       params={"startDate": start, "token": os.environ["TIINGO_API_KEY"]}, check_robots=False)
        r.raise_for_status()
        return parse_tiingo(r.json()), "tiingo"
    if os.environ.get("ALPHAVANTAGE_API_KEY"):
        r = client.get("https://www.alphavantage.co/query", check_robots=False, params={
            "function": "TIME_SERIES_DAILY", "symbol": ticker, "outputsize": "full",
            "datatype": "csv", "apikey": os.environ["ALPHAVANTAGE_API_KEY"]})
        r.raise_for_status()
        return [x for x in parse_alphavantage_csv(r.text) if x[0] >= start], "alphavantage"
    raise LookupError("no stock data key: set TIINGO_API_KEY or ALPHAVANTAGE_API_KEY")


def fetch_fred(client: httpx.Client, series_id: str) -> list[tuple]:
    # A plain HTTP/1.1 client: FRED resets HTTP/2 streams that carry browser-style headers.
    r = client.get("https://fred.stlouisfed.org/graph/fredgraph.csv", params={"id": series_id})
    r.raise_for_status()
    return parse_fred_csv(r.text)


def fetch_sec(client: httpx.Client, cik: str) -> list[tuple]:
    r = client.get(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json")
    r.raise_for_status()
    return parse_sec_facts(r.json())


def update(conn: sqlite3.Connection, cfg: dict, only: set[str] | None = None) -> dict:
    """Fetch everything in config/markets.yaml. One failing series is logged and skipped."""
    counts = {"equities": 0, "fred": 0, "sec": 0, "errors": 0}
    want = lambda part: only is None or part in only  # noqa: E731

    if want("equities") and not (os.environ.get("TIINGO_API_KEY") or os.environ.get("ALPHAVANTAGE_API_KEY")):
        log.warning("stocks skipped: set TIINGO_API_KEY or ALPHAVANTAGE_API_KEY (both free)")
        _log(conn, "equities", "*", 0, "no API key")
        counts["errors"] += 1
    elif want("equities"):
        years = int(str(cfg.get("history", "5y")).rstrip("y"))
        start = f"{datetime.now(timezone.utc).year - years}-01-01"
        # Alpha Vantage's free tier allows 5 calls a minute.
        gap = 13.0 if not os.environ.get("TIINGO_API_KEY") and os.environ.get("ALPHAVANTAGE_API_KEY") else 1.5
        with PoliteClient(throttle_s=gap) as client:
            for eq in cfg.get("equities", []):
                t = eq["ticker"]
                try:
                    rows, src = fetch_equity(client, t, start)
                    conn.executemany("INSERT OR REPLACE INTO equity_prices VALUES (?,?,?,?,?,?)",
                                     [(t, d, c, a, v, src) for d, c, a, v in rows])
                    _log(conn, src, t, len(rows))
                    counts["equities"] += len(rows)
                except Exception as e:  # noqa: BLE001 - keep going with the other tickers
                    log.warning("equity %s failed: %s", t, e)
                    _log(conn, "equity", t, 0, str(e)[:300])
                    counts["errors"] += 1
                conn.commit()

    if want("fred"):
        with httpx.Client(timeout=60, follow_redirects=True,
                          headers={"User-Agent": "car-pricing-tracker/0.1"}) as client:
            for sid in (cfg.get("fred") or {}):
                try:
                    rows = fetch_fred(client, sid)
                    time.sleep(1.0)
                    conn.executemany("INSERT OR REPLACE INTO macro_series VALUES (?,?,?)",
                                     [(sid, d, v) for d, v in rows])
                    _log(conn, "fred", sid, len(rows))
                    counts["fred"] += len(rows)
                except Exception as e:  # noqa: BLE001
                    log.warning("fred %s failed: %r", sid, e)
                    _log(conn, "fred", sid, 0, str(e)[:300])
                    counts["errors"] += 1
                conn.commit()

    ua = os.environ.get("SEC_USER_AGENT")
    if want("sec") and not ua:
        # SEC refuses automated clients that don't name a real contact (name and email).
        log.warning("SEC skipped: set SEC_USER_AGENT, e.g. 'Jane Doe jane@example.com'")
        _log(conn, "sec", "*", 0, "no SEC_USER_AGENT")
        counts["errors"] += 1
    elif want("sec"):
        # SEC's fair-access rules: a declared User-Agent with a contact, under 10 requests a
        # second. A plain client: SEC refuses requests dressed with browser headers.
        with httpx.Client(timeout=60, headers={"User-Agent": ua, "Accept-Encoding": "gzip, deflate"}) as client:
            for ticker, cik in (cfg.get("sec") or {}).items():
                try:
                    time.sleep(1.0)
                    rows = fetch_sec(client, cik)
                    conn.executemany("INSERT OR REPLACE INTO fundamentals VALUES (?,?,?,?,?,?,?)",
                                     [(ticker, *r) for r in rows])
                    _log(conn, "sec", ticker, len(rows))
                    counts["sec"] += len(rows)
                except Exception as e:  # noqa: BLE001
                    log.warning("sec %s failed: %s", ticker, e)
                    _log(conn, "sec", ticker, 0, str(e)[:300])
                    counts["errors"] += 1
                conn.commit()
    return counts
