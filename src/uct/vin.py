"""VIN decoding with NHTSA vPIC (free, public). Each VIN is decoded once and cached in `vehicles`."""
from __future__ import annotations

import logging
import time

import httpx

from . import db

log = logging.getLogger(__name__)

VPIC_BATCH_URL = "https://vpic.nhtsa.dot.gov/api/vehicles/DecodeVINValuesBatch/"
BATCH_SIZE = 50  # vPIC's documented maximum per call


def parse_vpic_row(row: dict) -> dict:
    """Map one vPIC flat-format result to our column names."""
    def g(key: str) -> str | None:
        val = (row.get(key) or "").strip()
        return val or None

    year = g("ModelYear")
    error_code = g("ErrorCode") or "0"
    # Code 0 is clean; 1-series codes are check-digit or partial issues but usually still decode.
    error = None if error_code.split(",")[0].strip() in {"0", "1"} else g("ErrorText")
    return {
        "vin": g("VIN"),
        "year": int(year) if year and year.isdigit() else None,
        "make": (g("Make") or "").title() or None,
        "model": g("Model"),
        "trim": g("Trim"),
        "series": g("Series"),
        "body_class": g("BodyClass"),
        "drive_type": g("DriveType"),
        "engine_cyl": g("EngineCylinders"),
        "engine_l": g("DisplacementL"),
        "fuel_type": g("FuelTypePrimary"),
        "error": error,
    }


def decode_batch(client: httpx.Client, items: list[tuple[str, int | None]]) -> list[dict]:
    data = ";".join(f"{vin},{year or ''}" for vin, year in items)
    resp = client.post(VPIC_BATCH_URL, data={"format": "json", "data": data}, timeout=60)
    resp.raise_for_status()
    return [parse_vpic_row(r) for r in resp.json().get("Results", [])]


def decode_pending(conn, pause_s: float = 1.0, limit: int = 5000) -> int:
    """Decode every VIN not yet decoded. Returns how many were decoded."""
    pending = [(r["vin"], r["year"]) for r in db.vins_to_decode(conn, limit)]
    if not pending:
        return 0
    done = 0
    headers = {"User-Agent": "used-car-pricing-tracker/0.1 (research project)"}
    with httpx.Client(headers=headers) as client:
        for i in range(0, len(pending), BATCH_SIZE):
            chunk = pending[i:i + BATCH_SIZE]
            try:
                results = decode_batch(client, chunk)
            except httpx.HTTPError as exc:
                log.warning("vPIC batch %d failed: %s", i // BATCH_SIZE, exc)
                time.sleep(pause_s * 5)
                continue
            for d in results:
                if d["vin"]:
                    db.save_decode(conn, d["vin"], d)
                    done += 1
            conn.commit()
            time.sleep(pause_s)
    log.info("vPIC: decoded %d of %d pending VINs", done, len(pending))
    return done
