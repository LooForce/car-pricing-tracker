"""Turn the database into comparison tables (CSV) and a short markdown summary."""
from __future__ import annotations

import csv
import sqlite3
from pathlib import Path
from statistics import median

GROUPS = ["KMX", "AN", "LAD", "CVNA"]


def _write(path: Path, rows: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as f:
        if not rows:
            f.write("")
            return path
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    return path


def coverage(conn: sqlite3.Connection) -> list[dict]:
    q = """SELECT COALESCE(dealer_group, 'other') AS dealer_group, COALESCE(market_id, 'national') AS market_id,
                  COUNT(*) AS listings, COUNT(DISTINCT vin) AS vins
           FROM v_latest GROUP BY 1, 2 ORDER BY 1, 2"""
    return [dict(r) for r in conn.execute(q)]


def like_for_like(conn: sqlite3.Connection) -> list[dict]:
    """Median price per dealer group in each like-for-like cell, plus each group's gap to
    the cell's cross-group median."""
    rows = conn.execute(
        """SELECT market_id, year, make, model, trim_key, drive_type, mileage_band, dealer_group,
                  price, mileage FROM v_latest_by_market WHERE dealer_group IS NOT NULL"""
    ).fetchall()
    cells: dict[tuple, dict[str, list]] = {}
    for r in rows:
        key = (r["market_id"], r["year"], r["make"], r["model"], r["trim_key"], r["drive_type"], r["mileage_band"])
        cells.setdefault(key, {}).setdefault(r["dealer_group"], []).append((r["price"], r["mileage"]))
    out = []
    for key, by_group in sorted(cells.items(), key=lambda kv: tuple(str(x) for x in kv[0])):
        if len(by_group) < 2:
            continue
        group_medians = {g: median(p for p, _ in v) for g, v in by_group.items()}
        cell_median = median(group_medians.values())
        row = dict(zip(["market_id", "year", "make", "model", "trim", "drive_type", "mileage_band"], key))
        for g in GROUPS:
            if g in by_group:
                row[f"{g}_n"] = len(by_group[g])
                row[f"{g}_median_price"] = round(group_medians[g])
                row[f"{g}_median_miles"] = round(median(m for _, m in by_group[g] if m is not None)) if any(m is not None for _, m in by_group[g]) else ""
                row[f"{g}_vs_cell_pct"] = round(100 * (group_medians[g] / cell_median - 1), 1)
            else:
                row.update({f"{g}_n": 0, f"{g}_median_price": "", f"{g}_median_miles": "", f"{g}_vs_cell_pct": ""})
        out.append(row)
    return out


def dealer_scorecard(cells: list[dict]) -> list[dict]:
    """Across all competing cells: how often each group is cheapest, and its median gap."""
    out = []
    for g in GROUPS:
        gaps = [c[f"{g}_vs_cell_pct"] for c in cells if c[f"{g}_vs_cell_pct"] != ""]
        cheapest = 0
        for c in cells:
            prices = {x: c[f"{x}_median_price"] for x in GROUPS if c[f"{x}_median_price"] != ""}
            if prices and min(prices, key=prices.get) == g:
                cheapest += 1
        out.append({
            "dealer_group": g,
            "cells_competing": len(gaps),
            "median_gap_vs_cell_pct": round(median(gaps), 1) if gaps else "",
            "cells_cheapest": cheapest,
            "share_cheapest_pct": round(100 * cheapest / len(gaps), 1) if gaps else "",
        })
    return out


def price_cuts(conn: sqlite3.Connection) -> list[dict]:
    q = """SELECT COALESCE(dealer_group,'other') AS dealer_group, COUNT(*) AS listings,
                  ROUND(AVG(days_listed), 1) AS avg_days_observed,
                  ROUND(100.0 * SUM(CASE WHEN price_cuts > 0 THEN 1 ELSE 0 END) / COUNT(*), 1) AS pct_with_cut,
                  ROUND(AVG(CASE WHEN price_cuts > 0 THEN total_cut END)) AS avg_total_cut
           FROM v_price_history GROUP BY 1 ORDER BY 1"""
    return [dict(r) for r in conn.execute(q)]


def write_reports(conn: sqlite3.Connection, out_dir: Path) -> list[Path]:
    cells = like_for_like(conn)
    score = dealer_scorecard(cells)
    paths = [
        _write(out_dir / "coverage.csv", coverage(conn)),
        _write(out_dir / "like_for_like.csv", cells),
        _write(out_dir / "dealer_scorecard.csv", score),
        _write(out_dir / "price_cuts.csv", price_cuts(conn)),
    ]
    lines = ["# Pricing summary", "", f"Competing like-for-like cells: {len(cells)}", "",
             "| Dealer | Cells | Median gap vs cell | Cheapest in |", "| --- | --- | --- | --- |"]
    for s in score:
        gap = f"{s['median_gap_vs_cell_pct']:+.1f}%" if s["median_gap_vs_cell_pct"] != "" else "n/a"
        share = f"{s['share_cheapest_pct']}%" if s["share_cheapest_pct"] != "" else "n/a"
        lines.append(f"| {s['dealer_group']} | {s['cells_competing']} | {gap} | {share} |")
    summary = out_dir / "summary.md"
    summary.write_text("\n".join(lines) + "\n")
    paths.append(summary)
    return paths
