"""Set the scraped listing prices beside stock prices, economic series and filings.

Reads data/pricing.db (the scraper's database, read only) and data/markets.db (from
`uct markets fetch`), and writes reports/markets/*.csv, summary.md and index.html.

Two horizons:
- Short: from the first scrape day. Per dealer group, a same-car price index (chained on
  cars seen on consecutive scrape days, so partial scrape days don't move it), a relative
  price gap vs like-for-like cells, and the stock's return over the same days.
  Correlations need 20+ paired days and are marked until then.
- Long: five years of monthly stock returns against used car CPI, rates, sentiment and
  the market, which works today without any scrape history.
"""
from __future__ import annotations

import csv
import json
import math
import sqlite3
from collections import defaultdict
from datetime import date, datetime, timezone
from pathlib import Path
from statistics import median

GROUPS = ["KMX", "AN", "LAD", "CVNA"]
TARGET_MODELS = {"F-150", "Silverado", "RAV4", "CR-V", "Camry", "Civic", "Corolla", "Rogue",
                 "Grand Cherokee", "Equinox"}
MIN_DAYS_FOR_CORR = 20
TEMPLATE = Path(__file__).with_name("overlay_template.html")


# ---------- small numeric helpers (no numpy needed in the workflow) ----------

def pearson(xs: list[float], ys: list[float]) -> float | None:
    pairs = [(x, y) for x, y in zip(xs, ys) if x is not None and y is not None]
    n = len(pairs)
    if n < 3:
        return None
    mx = sum(p[0] for p in pairs) / n
    my = sum(p[1] for p in pairs) / n
    sxx = sum((x - mx) ** 2 for x, _ in pairs)
    syy = sum((y - my) ** 2 for _, y in pairs)
    if sxx == 0 or syy == 0:
        return None
    return sum((x - mx) * (y - my) for x, y in pairs) / math.sqrt(sxx * syy)


def beta(ys: list[float], xs: list[float]) -> float | None:
    pairs = [(x, y) for x, y in zip(xs, ys) if x is not None and y is not None]
    n = len(pairs)
    if n < 3:
        return None
    mx = sum(p[0] for p in pairs) / n
    my = sum(p[1] for p in pairs) / n
    sxx = sum((x - mx) ** 2 for x, _ in pairs)
    return None if sxx == 0 else sum((x - mx) * (y - my) for x, y in pairs) / sxx


def _r(x, nd=2):
    return None if x is None else round(x, nd)


# ---------- scraped pricing, per day ----------

def fold_model(model: str | None) -> str | None:
    """Same folding as v_latest_all in views.sql."""
    if not model:
        return model
    if model.startswith("Silverado") and not any(k in model for k in ("2500", "3500", "EV")):
        return "Silverado"
    if (model.startswith("F150") or model.startswith("F-150")) and "Lightning" not in model:
        return "F-150"
    if model in ("Civic Si", "Civic Type R", "Civic Hatchback"):
        return "Civic"
    return model


def _band(miles):
    if miles is None:
        return "unknown"
    return "0-30k" if miles < 30000 else "30-60k" if miles < 60000 else "60-90k" if miles < 90000 else "90k+"


def _drive(d):
    if not d:
        return ""
    return "4wd/awd" if any(k in d for k in ("4WD", "AWD", "4x4")) else "2wd"


def daily_listings(pconn: sqlite3.Connection) -> list[dict]:
    """One row per listing per scrape day (lowest price seen that day), target models only."""
    q = """SELECT s.scrape_date AS d, l.listing_id AS lid, l.dealer_group AS g,
                  MIN(s.price) AS price, MAX(s.mileage) AS miles, v.year AS year,
                  COALESCE(v.make, v.listed_make) AS make, COALESCE(v.model, v.listed_model) AS model,
                  COALESCE(NULLIF(v.trim_key, ''), LOWER(TRIM(COALESCE(v.trim, '')))) AS trim_key,
                  v.drive_type AS drive
           FROM price_snapshots s
           JOIN listings l ON l.listing_id = s.listing_id
           JOIN vehicles v ON v.vin = l.vin
           WHERE s.price IS NOT NULL AND s.price > 1000
             AND (s.flags IS NULL OR s.flags NOT LIKE '%no_price%')
             AND l.dealer_group IN ('KMX','AN','LAD','CVNA')
           GROUP BY s.scrape_date, l.listing_id"""
    out = []
    for r in pconn.execute(q):
        m = fold_model(r["model"])
        if m not in TARGET_MODELS:
            continue
        out.append({"d": r["d"], "lid": r["lid"], "g": r["g"], "price": r["price"],
                    "cell": (r["year"], r["make"], m, r["trim_key"], _drive(r["drive"]), _band(r["miles"]))})
    return out


def pricing_signals(rows: list[dict]) -> list[dict]:
    """Per scrape day and dealer group:
    - listings: target-model cars seen that day (moves with scrape coverage, not just stock)
    - same_car_index: chained on cars seen both on this day and the group's previous day,
      exp(mean log price change), base 100 on the group's first day
    - pct_cut / pct_raised: share of those repeat cars whose price fell / rose
    - rel_gap_pct: median over national like-for-like cells of the group's median price vs
      the cross-group median in the cell (negative = cheaper than peers); blank on days
      when any group's scrape was partial, since the peer set then changes
    - partial: fewer than half the group's median daily count (a scrape problem that day)"""
    by_day: dict[str, dict[str, dict[int, tuple]]] = defaultdict(lambda: defaultdict(dict))
    for r in rows:
        by_day[r["d"]][r["g"]][r["lid"]] = (r["price"], r["cell"])
    days = sorted(by_day)
    typical = {g: median([len(by_day[d][g]) for d in days if by_day[d].get(g)] or [0]) for g in GROUPS}
    index = {g: None for g in GROUPS}
    prev_day = {g: None for g in GROUPS}
    out = []
    for d in days:
        # Relative gap in national cells, this day.
        cells: dict[tuple, dict[str, list[int]]] = defaultdict(lambda: defaultdict(list))
        for g, cars in by_day[d].items():
            for price, cell in cars.values():
                cells[cell][g].append(price)
        gaps = defaultdict(list)
        for by_g in cells.values():
            if len(by_g) < 2:
                continue
            meds = {g: median(p) for g, p in by_g.items()}
            mid = median(meds.values())
            for g, m in meds.items():
                gaps[g].append(100 * (m / mid - 1))
        # The gap depends on which groups are in the cells, so it is only kept on days when
        # all four groups were scraped in full.
        full_day = all(len(by_day[d].get(g) or {}) >= 0.5 * typical[g] > 0 for g in GROUPS)
        for g in GROUPS:
            cars = by_day[d].get(g) or {}
            if not cars:
                continue
            row = {"date": d, "dealer_group": g, "listings": len(cars),
                   "median_price": round(median(p for p, _ in cars.values())),
                   "same_car_index": None, "repeat_cars": 0, "pct_cut": None, "pct_raised": None,
                   "rel_gap_pct": _r(median(gaps[g]), 2) if gaps[g] and full_day else None,
                   "cells": len(gaps[g]),
                   "partial": int(len(cars) < 0.5 * typical[g])}
            if index[g] is None:
                index[g] = 100.0
            else:
                prev = by_day[prev_day[g]][g]
                common = [(prev[k][0], cars[k][0]) for k in cars.keys() & prev.keys()]
                if common:
                    index[g] *= math.exp(sum(math.log(b / a) for a, b in common) / len(common))
                    row["repeat_cars"] = len(common)
                    row["pct_cut"] = round(100 * sum(b < a for a, b in common) / len(common), 2)
                    row["pct_raised"] = round(100 * sum(b > a for a, b in common) / len(common), 2)
            row["same_car_index"] = round(index[g], 3)
            prev_day[g] = d
            out.append(row)
    return out


# ---------- market data helpers ----------

def closes(mconn: sqlite3.Connection) -> dict[str, list[tuple[str, float]]]:
    out = defaultdict(list)
    for r in mconn.execute("SELECT ticker, date, adj_close FROM equity_prices WHERE adj_close IS NOT NULL ORDER BY ticker, date"):
        out[r["ticker"]].append((r["date"], r["adj_close"]))
    return dict(out)


def series(mconn: sqlite3.Connection) -> dict[str, list[tuple[str, float]]]:
    out = defaultdict(list)
    for r in mconn.execute("SELECT series_id, date, value FROM macro_series ORDER BY series_id, date"):
        out[r["series_id"]].append((r["date"], r["value"]))
    return dict(out)


def asof(points: list[tuple[str, float]], d: str) -> float | None:
    """Last value on or before date d (points sorted by date)."""
    lo, hi = 0, len(points)
    while lo < hi:
        mid = (lo + hi) // 2
        if points[mid][0] <= d:
            lo = mid + 1
        else:
            hi = mid
    return points[lo - 1][1] if lo else None


def month_end(points: list[tuple[str, float]]) -> dict[str, float]:
    """Last value in each calendar month, keyed YYYY-MM."""
    out = {}
    for d, v in points:
        out[d[:7]] = v
    return out


def stock_overlay(signals: list[dict], px: dict, equities: list[dict]) -> list[dict]:
    """Each scrape day, each group: stock close as of that day and return since the first
    scrape day, next to the pricing signals. Benchmarks ride along as extra columns."""
    if not signals:
        return []
    first = min(s["date"] for s in signals)
    bench = [e["ticker"] for e in equities if e.get("benchmark")]
    tick = {e["group"]: e["ticker"] for e in equities if e.get("group")}
    out = []
    for s in signals:
        t = tick.get(s["dealer_group"])
        pts = px.get(t) or []
        c0, c = asof(pts, first), asof(pts, s["date"])
        row = {**s, "ticker": t, "close": _r(c),
               "stock_ret_since_start_pct": _r(100 * (c / c0 - 1)) if c and c0 else None}
        for b in bench:
            b0, b1 = asof(px.get(b) or [], first), asof(px.get(b) or [], s["date"])
            row[f"{b}_ret_since_start_pct"] = _r(100 * (b1 / b0 - 1)) if b0 and b1 else None
        out.append(row)
    return out


def short_horizon_corr(overlay: list[dict]) -> list[dict]:
    """Day-over-day changes: stock return vs same-car index change, and vs change in the
    relative price gap. Marked 'too few days' until MIN_DAYS_FOR_CORR pairs exist."""
    out = []
    for g in GROUPS:
        rows = sorted((r for r in overlay if r["dealer_group"] == g), key=lambda r: r["date"])
        d_ret, d_idx, d_gap = [], [], []
        for a, b in zip(rows, rows[1:]):
            if a["close"] and b["close"]:
                d_ret.append(100 * (b["close"] / a["close"] - 1))
                d_idx.append(100 * (b["same_car_index"] / a["same_car_index"] - 1))
                d_gap.append(None if a["rel_gap_pct"] is None or b["rel_gap_pct"] is None
                             else b["rel_gap_pct"] - a["rel_gap_pct"])
        n = len(d_ret)
        first, last = (rows[0], rows[-1]) if rows else ({}, {})
        out.append({
            "dealer_group": g, "ticker": (rows[0]["ticker"] if rows else None), "days": len(rows), "pairs": n,
            "stock_ret_pct": last.get("stock_ret_since_start_pct"),
            "same_car_index_chg_pct": _r(last["same_car_index"] - 100) if rows else None,
            "rel_gap_first": first.get("rel_gap_pct"), "rel_gap_latest": last.get("rel_gap_pct"),
            "corr_stock_vs_price_index": _r(pearson(d_ret, d_idx)),
            "corr_stock_vs_rel_gap": _r(pearson(d_ret, d_gap)),
            "status": "ok" if n >= MIN_DAYS_FOR_CORR else f"too few days ({n} of {MIN_DAYS_FOR_CORR})",
        })
    return out


def monthly_returns(points: list[tuple[str, float]]) -> dict[str, float]:
    me = month_end(points)
    ks = sorted(me)
    return {k: 100 * (me[k] / me[p] - 1) for p, k in zip(ks, ks[1:]) if me[p]}


def monthly_changes(points, pct: bool) -> dict[str, float]:
    me = month_end(points)
    ks = sorted(me)
    if pct:
        return {k: 100 * (me[k] / me[p] - 1) for p, k in zip(ks, ks[1:]) if me[p]}
    return {k: me[k] - me[p] for p, k in zip(ks, ks[1:])}


# Factors for the five-year monthly table: (key, label, how the monthly change is measured)
FACTORS = [
    ("SPY", "S&P 500 return", "stock"),
    ("CUSR0000SETA02", "Used car CPI, % change", "pct"),
    ("DGS10", "10-yr yield, change (pp)", "diff"),
    ("RIFLPBCIANM60NM", "Auto loan rate, change (pp)", "diff"),
    ("UMCSENT", "Consumer sentiment, change", "diff"),
    ("GASREGW", "Gasoline, % change", "pct"),
]


def macro_sensitivity(px: dict, ser: dict, equities: list[dict], months: int = 60) -> list[dict]:
    """Five years of monthly data: each stock's correlation with each factor's monthly
    change, its beta to the S&P 500, and the return over the window."""
    out = []
    factor_chg = {}
    for key, _, kind in FACTORS:
        if kind == "stock":
            factor_chg[key] = monthly_returns(px.get(key) or [])
        else:
            factor_chg[key] = monthly_changes(ser.get(key) or [], pct=(kind == "pct"))
    for e in equities:
        if e.get("benchmark") and e["ticker"] != "XLY":
            continue
        t = e["ticker"]
        rets = monthly_returns(px.get(t) or [])
        ks = sorted(rets)[-months:]
        row = {"ticker": t, "name": e["name"], "months": len(ks)}
        for key, label, _ in FACTORS:
            row[key] = _r(pearson([rets[k] for k in ks], [factor_chg[key].get(k) for k in ks]))
        row["beta_spy"] = _r(beta([rets[k] for k in ks], [factor_chg["SPY"].get(k) for k in ks]))
        pts = px.get(t) or []
        if ks and pts:
            me = month_end(pts)
            start = sorted(me)[max(0, len(me) - months - 1)]
            row["return_window_pct"] = _r(100 * (pts[-1][1] / me[start] - 1), 1)
        out.append(row)
    return out


def macro_snapshot(ser: dict, labels: dict) -> list[dict]:
    out = []
    for sid, (label, unit, grp) in labels.items():
        pts = ser.get(sid) or []
        if not pts:
            out.append({"series_id": sid, "label": label, "group": grp, "unit": unit, "latest_date": None})
            continue
        d, v = pts[-1]
        prev = pts[-2][1] if len(pts) > 1 else None
        yr = asof(pts, f"{int(d[:4]) - 1}{d[4:]}")
        pct_like = unit.startswith("percent")
        out.append({
            "series_id": sid, "label": label, "group": grp, "unit": unit, "latest_date": d, "latest": v,
            "prior": prev,
            "change": _r(v - prev, 3) if prev is not None else None,
            "yoy": (_r(v - yr, 2) if pct_like else _r(100 * (v / yr - 1), 2)) if yr else None,
            "yoy_unit": "pp" if pct_like else "%",
        })
    return out


def fundamentals(mconn: sqlite3.Connection, px: dict, equities: list[dict]) -> list[dict]:
    """Latest quarter per company from SEC frames. Q4 is derived as the full year minus
    Q1-Q3 when the filing has no Q4 frame (common: Q4 sits only in the 10-K)."""
    facts = defaultdict(dict)
    for r in mconn.execute("SELECT ticker, concept, period, period_end, value FROM fundamentals"):
        facts[(r["ticker"], r["concept"])][r["period"]] = (r["value"], r["period_end"])

    def quarters(t, c):
        f = facts.get((t, c), {})
        q = {}
        years = {p[2:6] for p in f if p.startswith("CY") and not p.endswith("I")}
        for y in years:
            for n in (1, 2, 3, 4):
                if f"CY{y}Q{n}" in f:
                    q[(int(y), n)] = f[f"CY{y}Q{n}"][0]
            if (int(y), 4) not in q and f"CY{y}" in f and all((int(y), n) in q for n in (1, 2, 3)):
                q[(int(y), 4)] = f[f"CY{y}"][0] - sum(q[(int(y), n)] for n in (1, 2, 3))
        return q

    tick = {e["group"]: e["ticker"] for e in equities if e.get("group")}
    out = []
    for g in GROUPS:
        t = tick.get(g, g)
        rev, gp, cogs = quarters(g, "revenue"), quarters(g, "gross_profit"), quarters(g, "cost_of_revenue")
        if not rev:
            out.append({"ticker": t})
            continue
        last = max(rev)
        ttm_keys = [k for k in sorted(rev) if k <= last][-4:]
        ttm = sum(rev[k] for k in ttm_keys) if len(ttm_keys) == 4 else None
        prior = rev.get((last[0] - 1, last[1]))
        g_profit = gp.get(last)
        if g_profit is None and last in cogs:
            g_profit = rev[last] - cogs[last]
        cost = cogs.get(last) or (rev[last] - g_profit if g_profit is not None else None)
        inv = facts.get((g, "inventory"), {})
        inv_last = max(((p, v) for p, v in inv.items() if p.endswith("I")), key=lambda kv: kv[1][1] or "", default=None)
        sh = facts.get((g, "shares"), {})
        sh_last = max(sh.items(), key=lambda kv: kv[1][1] or "", default=None)
        close = (px.get(t) or [(None, None)])[-1][1]
        mcap = close * sh_last[1][0] if close and sh_last else None
        out.append({
            "ticker": t, "quarter": f"{last[0]} Q{last[1]}",
            "revenue_bn": _r(rev[last] / 1e9, 2),
            "revenue_yoy_pct": _r(100 * (rev[last] / prior - 1), 1) if prior else None,
            "gross_margin_pct": _r(100 * g_profit / rev[last], 1) if g_profit is not None else None,
            "inventory_bn": _r(inv_last[1][0] / 1e9, 2) if inv_last else None,
            "inventory_days": _r(inv_last[1][0] / (cost / 91), 0) if inv_last and cost else None,
            "ttm_revenue_bn": _r(ttm / 1e9, 1) if ttm else None,
            "market_cap_bn": _r(mcap / 1e9, 1) if mcap else None,
            "price_to_sales": _r(mcap / ttm, 2) if mcap and ttm else None,
            "shares_date": sh_last[1][1] if sh_last else None,
        })
    return out


def affordability(signals: list[dict], ser: dict, pay: dict) -> list[dict]:
    """Monthly payment on each group's latest median target-model price, at the latest
    60-month bank rate plus a used-car spread, and what +1 point of rates adds."""
    rate_pts = ser.get("RIFLPBCIANM60NM") or []
    if not rate_pts:
        return []
    base = rate_pts[-1][1] + float(pay.get("used_rate_spread_pct", 0))
    n = int(pay.get("term_months", 60))
    down = float(pay.get("down_pct", 10)) / 100

    def pmt(principal, apr):
        r = apr / 100 / 12
        return principal * r / (1 - (1 + r) ** -n) if r else principal / n

    latest = {}
    for s in signals:
        if not s["partial"] and (s["dealer_group"] not in latest or s["date"] > latest[s["dealer_group"]]["date"]):
            latest[s["dealer_group"]] = s
    out = []
    for g in GROUPS:
        s = latest.get(g)
        if not s:
            continue
        p = s["median_price"] * (1 - down)
        out.append({"dealer_group": g, "date": s["date"], "median_price": s["median_price"],
                    "apr_pct": round(base, 2), "rate_date": rate_pts[-1][0], "term_months": n,
                    "monthly_payment": round(pmt(p, base)), "payment_plus_100bp": round(pmt(p, base + 1)),
                    "extra_per_100bp": round(pmt(p, base + 1) - pmt(p, base))})
    return out


# ---------- writers ----------

def _write(path: Path, rows: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as f:
        if rows:
            keys = list(dict.fromkeys(k for r in rows for k in r))
            w = csv.DictWriter(f, fieldnames=keys)
            w.writeheader()
            w.writerows(rows)
    return path


def _thin(points: list[tuple[str, float]], since: str) -> list[list]:
    """Weekly points (last trading day of each ISO week) from `since` on, for the page."""
    keep = {}
    for d, v in points:
        if d < since:
            continue
        y, w, _ = date.fromisoformat(d).isocalendar()
        keep[(y, w)] = [d, round(v, 3)]
    return list(keep.values())


def build(pconn: sqlite3.Connection, mconn: sqlite3.Connection, mcfg: dict, out_dir: Path) -> list[Path]:
    rows = daily_listings(pconn)
    sig = pricing_signals(rows)
    px = closes(mconn)
    ser = series(mconn)
    if not px.get("SPY") and ser.get("SP500"):
        px["SPY"] = ser["SP500"]   # FRED's S&P 500 index as the market benchmark
    eq = mcfg.get("equities", [])
    labels = {k: v for k, v in (mcfg.get("fred") or {}).items()}
    ov = stock_overlay(sig, px, eq)
    corr = short_horizon_corr(ov)
    sens = macro_sensitivity(px, ser, eq)
    snap = macro_snapshot(ser, labels)
    fund = fundamentals(mconn, px, eq)
    aff = affordability(sig, ser, mcfg.get("payment") or {})

    out_dir.mkdir(parents=True, exist_ok=True)
    paths = [
        _write(out_dir / "pricing_signals.csv", sig),
        _write(out_dir / "stock_overlay.csv", ov),
        _write(out_dir / "short_horizon_corr.csv", corr),
        _write(out_dir / "macro_sensitivity.csv", sens),
        _write(out_dir / "macro_snapshot.csv", snap),
        _write(out_dir / "fundamentals.csv", fund),
        _write(out_dir / "affordability.csv", aff),
    ]

    # Page data: daily closes from 30 days before the first scrape, weekly closes for 5 years.
    first = min((s["date"] for s in sig), default=date.today().isoformat())
    five = f"{int(first[:4]) - 5}{first[4:]}"
    pre = date.fromordinal(date.fromisoformat(first).toordinal() - 30).isoformat()
    fetched = mconn.execute("SELECT MAX(fetched_at) FROM fetch_log WHERE error IS NULL").fetchone()[0]
    data = {
        "generated": datetime.now(timezone.utc).isoformat(timespec="minutes"),
        "fetched": fetched,
        "first_scrape": first,
        "min_days": MIN_DAYS_FOR_CORR,
        "equities": eq,
        "signals": sig,
        "daily_px": {t: [[d, round(v, 3)] for d, v in p if d >= pre] for t, p in px.items()},
        "weekly_px": {t: _thin(p, five) for t, p in px.items()},
        "macro": {sid: [[d, v] for d, v in pts if d >= five] for sid, pts in ser.items()},
        "macro_labels": labels,
        "corr": corr, "sensitivity": sens, "factors": [[k, lbl] for k, lbl, _ in FACTORS],
        "snapshot": snap, "fundamentals": fund, "affordability": aff,
        "payment": mcfg.get("payment") or {},
    }
    if TEMPLATE.exists():
        html = TEMPLATE.read_text().replace("/*__DATA__*/null", json.dumps(data, separators=(",", ":")))
        (out_dir / "index.html").write_text(html)
        paths.append(out_dir / "index.html")
    paths.append(_summary(out_dir / "summary.md", corr, sens, snap, fund, aff))
    return paths


def _fmt(v, suffix="", plus=False):
    if v is None or v == "":
        return "n/a"
    return (f"{v:+}" if plus else f"{v}") + suffix


def _summary(path, corr, sens, snap, fund, aff) -> Path:
    L = ["# Market and economy overlay", ""]
    L += ["## Since scraping began", "",
          "| Group | Days | Stock | Same-car price index | Relative gap (first → latest) | Status |",
          "| --- | --- | --- | --- | --- | --- |"]
    for c in corr:
        L.append(f"| {c['dealer_group']} | {c['days']} | {_fmt(c['stock_ret_pct'], '%', True)} | "
                 f"{_fmt(c['same_car_index_chg_pct'], '%', True)} | {_fmt(c['rel_gap_first'], '%')} → "
                 f"{_fmt(c['rel_gap_latest'], '%')} | {c['status']} |")
    L += ["", "## Five-year monthly correlations", "",
          "| Ticker | Months | " + " | ".join(lbl for _, lbl, _ in FACTORS) + " | Beta to S&P |",
          "| --- | --- | " + " | ".join("---" for _ in FACTORS) + " | --- |"]
    for s in sens:
        L.append(f"| {s['ticker']} | {s['months']} | " + " | ".join(_fmt(s.get(k)) for k, _, _ in FACTORS)
                 + f" | {_fmt(s.get('beta_spy'))} |")
    L += ["", "## Economy, latest", "", "| Series | Date | Latest | Change | Year over year |", "| --- | --- | --- | --- | --- |"]
    for m in snap:
        L.append(f"| {m['label']} | {m.get('latest_date') or 'n/a'} | {_fmt(m.get('latest'))} | "
                 f"{_fmt(m.get('change'), '', True)} | {_fmt(m.get('yoy'), ' ' + m.get('yoy_unit', ''), True)} |")
    L += ["", "## Fundamentals (SEC filings)", "", "| Ticker | Quarter | Revenue $bn | YoY | Gross margin | Inventory days | Mkt cap $bn | P/S |",
          "| --- | --- | --- | --- | --- | --- | --- | --- |"]
    for f in fund:
        L.append(f"| {f['ticker']} | {f.get('quarter', 'n/a')} | {_fmt(f.get('revenue_bn'))} | {_fmt(f.get('revenue_yoy_pct'), '%', True)} | "
                 f"{_fmt(f.get('gross_margin_pct'), '%')} | {_fmt(f.get('inventory_days'))} | {_fmt(f.get('market_cap_bn'))} | {_fmt(f.get('price_to_sales'))} |")
    if aff:
        L += ["", "## Affordability", "", "| Group | Median price | APR | Monthly payment | +1 pt rate adds |", "| --- | --- | --- | --- | --- |"]
        for a in aff:
            L.append(f"| {a['dealer_group']} | ${a['median_price']:,} | {a['apr_pct']}% | ${a['monthly_payment']:,} | ${a['extra_per_100bp']} |")
    path.write_text("\n".join(L) + "\n")
    return path
