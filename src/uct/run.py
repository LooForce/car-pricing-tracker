"""Command line entry point.

    python -m uct run                     # full daily run: every source, model and market
    python -m uct run --sources carmax --markets dfw --models 2   # a small test run
    python -m uct decode                  # decode new VINs with NHTSA vPIC
    python -m uct report                  # write like-for-like comparison CSVs to reports/
"""
from __future__ import annotations

import argparse
import json
from dataclasses import asdict
import logging
import sqlite3
import sys
from pathlib import Path

import yaml

from . import db, report, vin
from .db import dump_raw, utcnow
from .groups import GroupMatcher
from .http import Blocked, Disallowed, PoliteClient

log = logging.getLogger("uct")
ROOT = Path(__file__).resolve().parents[2]
ALL_SOURCES = ["carmax", "carvana", "driveway", "capitalone", "carscom", "autonation"]
# Cars.com and autonation.com block automated browsers, so the default run skips them.
DEFAULT_SOURCES = ["carmax", "carvana", "driveway", "capitalone"]


def load_config(path: Path) -> dict:
    cfg = yaml.safe_load(path.read_text())
    stores_path = path.with_name("stores.yaml")
    cfg["stores"] = yaml.safe_load(stores_path.read_text()) if stores_path.exists() else {}
    return cfg


def save_sample(source: str, raw: dict) -> None:
    """Keep one raw record per source in the repo, to check field names after site changes."""
    out = ROOT / "reports" / "samples"
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{source}.json").write_text(json.dumps(raw, indent=2, default=str)[:200_000])


def build_sources(names: list[str], cfg: dict):
    """Create the requested sources. Browser sources share one headless Chromium."""
    throttle = cfg.get("throttle_seconds", 4)
    max_pages = cfg.get("max_pages_per_search", 10)
    out, closers, browser = {}, [], None

    def get_browser():
        nonlocal browser
        if browser is None:
            from .sources.browser import BrowserSession
            browser = BrowserSession(throttle_s=throttle)
            closers.append(browser.close)
        return browser

    for name in names:
        if name == "carmax":
            from .sources.carmax import CarMaxSource
            client = PoliteClient(throttle)
            closers.append(client.close)
            out[name] = CarMaxSource(client, max_pages)
        elif name == "carvana":
            from .sources.carvana import CarvanaSource
            client = PoliteClient(throttle)
            closers.append(client.close)
            out[name] = CarvanaSource(client, max_pages=cfg.get("carvana_max_pages", 40))
        elif name == "carscom":
            from .sources.browser import CarsComSource
            matcher = GroupMatcher(cfg["dealer_groups"], cfg.get("stores"))
            out[name] = CarsComSource(get_browser(), matcher, max_pages)
        elif name == "driveway":
            from .sources.driveway import DrivewaySource
            out[name] = DrivewaySource(get_browser(), max_pages=cfg.get("driveway_max_pages", 40),
                                       lookup_states={m["state"] for m in cfg["markets"]})
        elif name == "capitalone":
            from .sources.capitalone import CapitalOneSource
            matcher = GroupMatcher(cfg["dealer_groups"], cfg.get("stores"))
            out[name] = CapitalOneSource(get_browser(), matcher, cfg.get("capitalone_max_pages", 8),
                                         cfg.get("capitalone_keep_other_dealers", False))
        elif name == "autonation":
            spec = (cfg.get("cross_check") or {}).get(name)
            if not spec or not spec.get("url_template"):
                log.warning("%s: no url_template in config cross_check; skipping", name)
                continue
            from .sources.browser import CaptureSource
            out[name] = CaptureSource(name, spec["group"], spec["url_template"], get_browser())
        else:
            raise SystemExit(f"unknown source {name}")
    return out, closers


def run(args, cfg: dict) -> int:
    conn = db.connect(args.db)
    db.seed_targets(conn, cfg)
    raw_dir = Path(args.raw_dir)
    markets = [m for m in cfg["markets"] if args.markets in (None, "all") or m["id"] in args.markets.split(",")]
    models = cfg["models"][: args.models] if args.models else cfg["models"]
    names = args.sources.split(",") if args.sources else DEFAULT_SOURCES
    sources, closers = build_sources(names, cfg)
    total_errors = 0
    jsonl = open(args.out_jsonl, "a") if getattr(args, "out_jsonl", None) else None
    if jsonl is not None:
        closers.append(jsonl.close)
    try:
        for name, src in sources.items():
            run_id = db.start_run(conn, name)
            searches = rows = errors = 0
            notes = []
            search_markets = markets[:1] if src.national else markets
            for model_cfg in models:
                if name not in model_cfg and name in ("carmax", "carvana", "carscom"):
                    continue
                for market in search_markets:
                    searches += 1
                    scraped_at = utcnow()
                    try:
                        for event in src.search(model_cfg, cfg["years"], market):
                            if event[0] == "raw":
                                if not args.no_raw:
                                    dump_raw(raw_dir, name, event[1], event[2])
                            else:
                                if rows == 0:
                                    save_sample(name, event[1].raw)
                                if jsonl is not None:
                                    rec = {k: v for k, v in asdict(event[1]).items() if k != "raw"}
                                    jsonl.write(json.dumps({**rec, "scraped_at": scraped_at}) + "\n")
                                else:
                                    db.save_listing(conn, event[1], run_id, scraped_at)
                                rows += 1
                        conn.commit()
                    except Disallowed as exc:
                        errors += 1
                        notes.append(f"robots.txt disallows {exc}")
                        log.error("%s: robots.txt disallows %s; stopping this source", name, exc)
                        break
                    except Blocked as exc:
                        errors += 1
                        notes.append(str(exc))
                        log.error("%s: blocked (%s); stopping this source for today", name, exc)
                        break
                    except Exception as exc:  # noqa: BLE001 - one bad search must not end the run
                        errors += 1
                        notes.append(f"{model_cfg['model']}/{market['id']}: {exc!r}"[:300])
                        log.exception("%s: %s in %s failed", name, model_cfg["model"], market["id"])
                    log.info("%s: %s %s -> %d rows so far", name, model_cfg["model"], market["id"], rows)
                else:
                    continue
                break  # a Blocked/Disallowed break above ends this source
            db.finish_run(conn, run_id, searches, rows, errors, "; ".join(notes[:20]))
            total_errors += errors
            log.info("%s done: %d searches, %d rows, %d errors", name, searches, rows, errors)
    finally:
        for close in closers:
            try:
                close()
            except Exception:  # noqa: BLE001
                pass
    if not args.skip_decode and jsonl is None:
        vin.decode_pending(conn)
    conn.close()
    return 0


def load(paths: list[str], conn) -> int:
    """Load listing files written by `run --out-jsonl` (parallel jobs) into the database."""
    from .models import Listing
    by_source: dict[str, list[dict]] = {}
    for path in paths:
        for line in Path(path).read_text().splitlines():
            if line.strip():
                rec = json.loads(line)
                by_source.setdefault(rec["source"], []).append(rec)
    total = 0
    for source, recs in by_source.items():
        run_id = db.start_run(conn, source)
        for rec in recs:
            scraped_at = rec.pop("scraped_at")
            db.save_listing(conn, Listing(**rec), run_id, scraped_at)
        conn.commit()
        db.finish_run(conn, run_id, 0, len(recs), 0, f"loaded from {len(paths)} file(s)")
        total += len(recs)
        log.info("loaded %d %s listings", len(recs), source)
    return total


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="uct", description="Used car pricing tracker")
    p.add_argument("--config", default=str(ROOT / "config" / "targets.yaml"))
    p.add_argument("--db", default=str(ROOT / "data" / "pricing.db"))
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="scrape listings into the database")
    r.add_argument("--sources", help=f"comma list from {ALL_SOURCES}; default all")
    r.add_argument("--markets", help="comma list of market ids, or all")
    r.add_argument("--models", type=int, help="only the first N models (for testing)")
    r.add_argument("--raw-dir", default=str(ROOT / "data" / "raw"))
    r.add_argument("--no-raw", action="store_true", help="don't keep raw responses")
    r.add_argument("--skip-decode", action="store_true")
    r.add_argument("--out-jsonl", help="write listings to this file instead of the database")
    ld = sub.add_parser("load", help="load listing files from parallel jobs into the database")
    ld.add_argument("files", nargs="+")
    sub.add_parser("decode", help="decode new VINs with NHTSA vPIC")
    rep = sub.add_parser("report", help="write comparison CSVs")
    rep.add_argument("--out", default=str(ROOT / "reports"))
    mk = sub.add_parser("markets", help="stock, economic and filing data beside the listing prices")
    mk.add_argument("action", choices=["fetch", "report", "all"])
    mk.add_argument("--markets-db", default=str(ROOT / "data" / "markets.db"))
    mk.add_argument("--markets-config", default=str(ROOT / "config" / "markets.yaml"))
    mk.add_argument("--only", help="fetch only these parts: equities,fred,sec")
    mk.add_argument("--out", default=str(ROOT / "reports" / "markets"))
    args = p.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load_config(Path(args.config))
    if args.cmd == "run":
        return run(args, cfg)
    if args.cmd == "markets":
        return markets_cmd(args)
    conn = db.connect(args.db)
    if args.cmd == "load":
        db.seed_targets(conn, cfg)
        load(args.files, conn)
    elif args.cmd == "decode":
        vin.decode_pending(conn)
    elif args.cmd == "report":
        db.seed_targets(conn, cfg)  # also re-applies driveway_city_markets
        for path in report.write_reports(conn, Path(args.out)):
            print(path)
    return 0


def markets_cmd(args) -> int:
    from . import markets, overlay
    mcfg = markets.load_config(args.markets_config)
    mconn = markets.connect(args.markets_db)
    if args.action in ("fetch", "all"):
        only = set(args.only.split(",")) if args.only else None
        print(markets.update(mconn, mcfg, only))
    if args.action in ("report", "all"):
        # Read the scraper's database without writing to it (no views rebuilt, no migrations).
        pconn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
        pconn.row_factory = sqlite3.Row
        for path in overlay.build(pconn, mconn, mcfg, Path(args.out)):
            print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
