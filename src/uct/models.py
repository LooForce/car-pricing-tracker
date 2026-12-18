"""Shared types: one Listing is one car seen at one store by one source on one run."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

VIN_RE = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$")
_TRANSLIT = {
    **{str(d): d for d in range(10)},
    "A": 1, "B": 2, "C": 3, "D": 4, "E": 5, "F": 6, "G": 7, "H": 8,
    "J": 1, "K": 2, "L": 3, "M": 4, "N": 5, "P": 7, "R": 9,
    "S": 2, "T": 3, "U": 4, "V": 5, "W": 6, "X": 7, "Y": 8, "Z": 9,
}
_WEIGHTS = [8, 7, 6, 5, 4, 3, 2, 10, 0, 9, 8, 7, 6, 5, 4, 3, 2]


def normalize_vin(vin: Any) -> str | None:
    """Uppercase and validate a VIN's characters. Returns None if it can't be a VIN."""
    if not vin:
        return None
    v = str(vin).strip().upper()
    return v if VIN_RE.match(v) else None


def vin_checksum_ok(vin: str) -> bool:
    """North American check digit (position 9). True for valid post-1981 VINs."""
    total = sum(_TRANSLIT[c] * w for c, w in zip(vin, _WEIGHTS))
    check = total % 11
    return vin[8] == ("X" if check == 10 else str(check))


_TRIM_NOISE = re.compile(
    r"\b(\d+(\s+\d/\d)?\s*ft|crew\s*cab|double\s*cab|regular\s*cab|extended\s*cab|"
    r"supercrew|supercab|quad\s*cab|access\s*cab|king\s*cab|cab|pickup|sedan|hatchback|"
    r"coupe|suv|4d|2d|4dr|2dr|awd|4wd|fwd|rwd|2wd|4x4|4x2|\d\.\dl?|v6|v8|i4|turbo|hybrid)\b",
    re.I,
)


def trim_key(trim: str | None) -> str:
    """Comparable trim: 'LT 5 3/4 ft' and 'LT' both become 'lt'; 'LT Trail Boss' stays distinct."""
    if not trim:
        return ""
    t = _TRIM_NOISE.sub(" ", trim.replace("-", " "))
    return " ".join(t.lower().split())


def to_int(value: Any) -> int | None:
    """Parse prices and mileages like '$24,998', '24998.0' or 24998 into an int."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(round(value))
    digits = re.sub(r"[^\d.]", "", str(value))
    if not digits or digits == ".":
        return None
    try:
        return int(round(float(digits)))
    except ValueError:
        return None


@dataclass
class Listing:
    source: str                    # carmax | carvana | carscom | autonation | driveway
    vin: str
    price: int | None
    mileage: int | None
    year: int | None = None
    make: str | None = None
    model: str | None = None
    trim: str | None = None
    dealer_group: str | None = None  # KMX | AN | LAD | CVNA | None (other dealer)
    store_name: str | None = None
    store_zip: str | None = None
    store_city: str | None = None
    store_state: str | None = None
    source_listing_id: str | None = None
    url: str | None = None
    fees: int | None = None          # Carvana delivery or CarMax transfer fee when shown
    original_price: int | None = None
    distance_mi: float | None = None
    market_id: str | None = None
    location_id: str | None = None   # Carvana: the site where the car physically sits
    flags: list[str] = field(default_factory=list)  # e.g. no_price, vin_checksum_fail
    raw: dict[str, Any] = field(default_factory=dict)

    def finalize(self) -> "Listing | None":
        """Validate and flag. Returns None when there is no usable VIN."""
        vin = normalize_vin(self.vin)
        if vin is None:
            return None
        self.vin = vin
        if not vin_checksum_ok(vin):
            self.flags.append("vin_checksum_fail")
        if self.price is None or self.price < 1000:
            self.flags.append("no_price")
        if self.mileage is None:
            self.flags.append("no_mileage")
        return self
