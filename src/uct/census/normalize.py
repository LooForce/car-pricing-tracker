"""One key per nameplate, so the same car is counted together across sources.

Sources spell models differently (CarMax "F150", Carvana "F-150", Capital One "Silverado
1500 LTD"), and split powertrains into separate models ("RAV4 Hybrid", "RAV4 Prime"). The
census counts nameplates, the way published used-sales rankings do, so:
  * case, spaces and punctuation are ignored ("F150" == "F-150");
  * powertrain and package suffixes fold into the base model: Hybrid, Plug-In Hybrid, Prime,
    4xe, Limited/LTD and Classic (old body sold alongside the new), Si, Type R, L (3-row);
  * different vehicles stay apart: Corolla Cross, Grand Highlander, Silverado 2500HD,
    F-150 Lightning (an EV with its own pricing), Santa Cruz, etc.
"""
from __future__ import annotations

import re

MAKE_ALIASES = {"chevy": "chevrolet", "ram trucks": "ram", "mercedes benz": "mercedes-benz",
                "land rover": "land rover"}
# Suffixes removed from the end of a model name, repeatedly.
SUFFIXES = [r"plug[- ]?in hybrid", r"hybrid", r"prime", r"4xe", r"ltd", r"limited", r"classic",
            r"type r", r"si", r"l", r"phev"]
_SUFFIX_RE = re.compile(r"\s+(" + "|".join(SUFFIXES) + r")$", re.I)
KEEP_EV = {"f150lightning", "ioniq5", "ioniq6", "mache", "bolt", "bolteuv", "equinoxev",
           "blazerev", "silverado1500ev", "kona", "niro"}
MODEL_ALIASES = {"f150": "f150", "1500": "1500", "ram1500": "1500", "grandcherokeewk": "grandcherokee"}


def model_key(make: str | None, model: str | None) -> str | None:
    if not make or not model:
        return None
    mk = re.sub(r"\s+", " ", make.strip().lower())
    mk = MAKE_ALIASES.get(mk, mk)
    m = re.sub(r"\s+", " ", model.strip().lower())
    if mk == "dodge" and m.startswith("ram"):
        mk, m = "ram", m[3:].strip()
    if mk == "ram" and m.startswith("ram "):
        m = m[4:]
    m = re.sub(r"\s+(crew|double|quad|regular|extended|access) cab.*$", "", m)
    flat = re.sub(r"[^a-z0-9]", "", m)
    if flat not in KEEP_EV:
        prev = None
        while prev != m:
            prev = m
            m = _SUFFIX_RE.sub("", m)
    flat = re.sub(r"[^a-z0-9]", "", m)
    flat = MODEL_ALIASES.get(flat, flat)
    return f"{re.sub(r'[^a-z0-9]', '', mk)}|{flat}"
