"""Print the top nameplates in one census file, for a quick look or a live demo.

    python -m uct.census.peek census/data/demo/carmax.jsonl.gz [--top 10] [--market las]
"""
from __future__ import annotations

import argparse
import gzip
import json
from collections import Counter


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("path")
    ap.add_argument("--top", type=int, default=10)
    ap.add_argument("--market")
    a = ap.parse_args(argv)
    cnt, years, names, n = Counter(), Counter(), {}, 0
    with gzip.open(a.path, "rt") as f:
        for line in f:
            r = json.loads(line)
            if a.market and r.get("market") != a.market:
                continue
            if r.get("offering") and r["offering"] != "Used":
                continue
            n += 1
            if r.get("key"):
                cnt[r["key"]] += 1
                names.setdefault(r["key"], f"{r['make']} {r['model']}")
            years[r.get("year")] += 1
    print(f"{n:,} used cars, {len(cnt):,} nameplates")
    for i, (k, v) in enumerate(cnt.most_common(a.top), 1):
        print(f"{i:>3}. {names[k]:<28} {v:>6,}  {100 * v / n:5.2f}%")
    top_years = sorted(years.items(), key=lambda kv: -kv[1])[:5]
    print("busiest model years:", ", ".join(f"{y} ({c:,})" for y, c in top_years))


if __name__ == "__main__":
    main()
