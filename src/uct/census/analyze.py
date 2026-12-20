"""Rank used nameplates by scraped volume and pick representative model years.

    python -m uct.census.analyze --date 2026-12-18 [--prev 2026-12-15]

Reads census/data/<date>/ and writes census/report/:
  ranking.csv        one row per nameplate: each source's share and rank, the composite
                     volume index, flow signals, and the published (iSeeCars 2025) rank
  model_years.csv    top-10 nameplates x model year: pooled share of listings
  metro_ranks.csv    the top 10 inside each metro (CarMax + Capital One)
  summary.json       numbers quoted in the write-up

Volume index: each source's share of its own inventory, averaged with equal weight across
the sources that measure the whole market (CarMax 10 metros, Carvana national, Capital One
all dealers in the 10 metros). Equal weights keep one big source from deciding the ranking.
Driveway counts only the candidate models, so it is shown beside the index, not in it.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import json
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

from .collect import PUBLISHED, ROOT
from .normalize import model_key

ISEECARS_2025 = {model_key(*p.split("|")): i + 1 for i, p in enumerate(PUBLISHED)}
CURRENT_10 = [model_key(*p.split("|")) for p in [
    "Ford|F-150", "Chevrolet|Silverado 1500", "Toyota|RAV4", "Honda|CR-V", "Toyota|Camry",
    "Honda|Civic", "Toyota|Corolla", "Nissan|Rogue", "Jeep|Grand Cherokee", "Chevrolet|Equinox"]]


def rows(path: Path):
    if path.exists():
        with gzip.open(path, "rt") as f:
            for line in f:
                yield json.loads(line)


def share(c: Counter) -> dict:
    t = sum(c.values()) or 1
    return {k: v / t for k, v in c.items()}


def rank(d: dict) -> dict:
    return {k: i + 1 for i, (k, _) in enumerate(sorted(d.items(), key=lambda kv: -kv[1]))}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", required=True)
    ap.add_argument("--prev", help="earlier census date, for listings removed since then")
    ap.add_argument("--recent-days", type=int, default=14)
    a = ap.parse_args(argv)
    d = ROOT / "census" / "data" / a.date
    out = ROOT / "census" / "report"
    out.mkdir(parents=True, exist_ok=True)
    asof = datetime.fromisoformat(a.date).replace(tzinfo=timezone.utc)
    names: dict[str, str] = {}

    # ---- CarMax (10 metros) and Carvana (national): VIN-level
    cmx, cmx_recent, cmx_res, cmx_metro = Counter(), Counter(), Counter(), defaultdict(Counter)
    years = defaultdict(Counter)            # key -> year -> listings (all sources pooled)
    cmx_vins, cvn_vins = {}, {}
    for r in rows(d / "carmax.jsonl.gz"):
        k = r.get("key")
        if not k:
            continue
        names.setdefault(k, f"{r['make']} {r['model']}")
        cmx[k] += 1
        cmx_metro[r["market"]][k] += 1
        cmx_vins[r["vin"]] = k
        years[k][r.get("year")] += 1
        if r.get("reserved"):
            cmx_res[k] += 1
        if r.get("listed"):
            try:
                age = (asof - datetime.fromisoformat(r["listed"].replace("Z", "+00:00"))).days
                if age <= a.recent_days:
                    cmx_recent[k] += 1
            except ValueError:
                pass
    cvn, cvn_pend, cvn_recent, cvn_new = Counter(), Counter(), Counter(), 0
    for r in rows(d / "carvana.jsonl.gz"):
        k = r.get("key")
        if not k:
            continue
        if r.get("offering") and r["offering"] != "Used":
            cvn_new += 1        # new Stellantis partner cars listed on Carvana: not used
            continue
        if "RecentlyAdded" in (r.get("tags") or []):
            cvn_recent[k] += 1  # first made purchasable within the last 72 hours
        names.setdefault(k, f"{r['make']} {r['model']}")
        cvn[k] += 1
        cvn_vins[r["vin"]] = k
        years[k][r.get("year")] += 1
        if r.get("pending"):
            cvn_pend[k] += 1

    # ---- Capital One: every dealer within 25 miles of each metro center
    c1, c1_metro = Counter(), defaultdict(Counter)
    c1_names = defaultdict(Counter)
    p = d / "c1_makes.json"
    if p.exists():
        for mid, mk in json.loads(p.read_text())["markets"].items():
            for s in (mk.get("makes") or {}).values():
                for raw, v in (s.get("models_25mi") or {}).items():
                    make, model = raw.split("~", 1)
                    k = model_key(make, model)
                    c1_names[k][f"{make} {model}"] += v
                    c1[k] += v
                    c1_metro[mid][k] += v
    for k, cn in c1_names.items():
        names[k] = cn.most_common(1)[0][0]
    c1_recent, c1_50 = Counter(), Counter()
    p = d / "c1_models.json"
    if p.exists():
        for mid, models in json.loads(p.read_text())["markets"].items():
            for k, s in models.items():
                c1_recent[k] += s.get("recent_arrivals_25mi") or 0
                c1_50[k] += (s.get("radius") or {}).get("50") or 0
                for y, v in (s.get("years_25mi") or {}).items():
                    try:
                        years[k][int(y)] += v or 0
                    except ValueError:
                        pass
    dw = {}
    p = d / "driveway_models.json"
    if p.exists():
        dw = {k: v.get("national_used") or 0 for k, v in json.loads(p.read_text())["models"].items()}

    # ---- removals since the previous census (VINs gone = sold or wholesaled)
    removed = {}
    if a.prev:
        pd_ = ROOT / "census" / "data" / a.prev
        for src, now in (("carmax", cmx_vins), ("carvana", cvn_vins)):
            # A car counts only if its metro and store are still in scope: a metro or store
            # dropped from the scope between snapshots is not a removal.
            now_scope = {(r["market"], r.get("store")) for r in rows(d / f"{src}.jsonl.gz")}
            before = {r["vin"]: r.get("key") for r in rows(pd_ / f"{src}.jsonl.gz")
                      if r.get("key") and r.get("offering", "Used") == "Used"
                      and (r.get("market"), r.get("store")) in now_scope}
            gone, base = Counter(), Counter()
            for vin, k in before.items():
                base[k] += 1
                if vin not in now:
                    gone[k] += 1
            removed[src] = (gone, base)

    # ---- composite volume index
    sh = {"carmax": share(cmx), "carvana": share(cvn), "c1": share(c1)}
    sh = {s: v for s, v in sh.items() if v}
    rk = {s: rank(v) for s, v in sh.items()}
    keys = set().union(*[set(v) for v in sh.values()])
    index = {k: sum(v.get(k, 0) for v in sh.values()) / len(sh) for k in keys}
    irank = rank(index)
    flow_parts = {}
    if cmx_recent:
        flow_parts["cmx_recent"] = share(cmx_recent)
    if c1_recent:
        flow_parts["c1_recent"] = share(c1_recent)
    if cvn_recent:
        flow_parts["cvn_recent"] = share(cvn_recent)
    if cvn_pend:
        flow_parts["cvn_pending"] = share(cvn_pend)   # sold, awaiting delivery or pickup
    for src, (gone, _) in removed.items():
        flow_parts[f"{src}_removed"] = share(gone)
    flow = {k: sum(v.get(k, 0) for v in flow_parts.values()) / len(flow_parts) for k in keys} if flow_parts else {}
    frank = rank(flow) if flow else {}

    # Final score: half stock (volume index), half movement (flow index).
    final = {k: (index[k] + flow.get(k, 0)) / 2 for k in keys} if flow else dict(index)
    frank_final = rank(final)
    top = sorted(keys, key=lambda k: -final[k])

    # Robustness: the top 10 under 8 scorings; a model is recommended if it makes 5 or more.
    def top10(score):
        return [k for k, _ in sorted(score.items(), key=lambda kv: -kv[1])[:10]]
    rem_parts = [share(g) for g, _ in removed.values()]
    scorings = {
        "main": final, "stock": index, "movement": flow or index,
        "removals": {k: sum(p.get(k, 0) for p in rem_parts) for k in keys} if rem_parts else index,
        "all_dealers": sh.get("c1", index),
    }
    for left_out in sh:
        rest = [v for s_, v in sh.items() if s_ != left_out]
        scorings[f"no_{left_out}"] = {k: sum(v.get(k, 0) for v in rest) for k in keys}
    top10_count = Counter(k for sc in scorings.values() for k in top10(sc))
    recommended = [k for k in top if top10_count[k] >= 5]
    fields = ["rank", "nameplate", "key", "score_pct", "volume_rank", "volume_index_pct", "carmax_share_pct", "carmax_rank",
              "carvana_share_pct", "carvana_rank", "c1_share_pct", "c1_rank", "ranks_min_max",
              "carmax_listings", "carvana_listings", "c1_listings_25mi", "c1_listings_50mi",
              "driveway_national", "carmax_new_14d", "carvana_new_72h", "carvana_pending", "carvana_pending_rate_pct",
              "c1_recent_arrivals", "flow_index_pct", "flow_rank", "carmax_removed_pct",
              "carvana_removed_pct", "iseecars_2025_rank", "in_current_list", "top10_in_n_of_8"]
    with open(out / "ranking.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for k in top[:60]:
            rs = [rk[s].get(k) for s in rk if rk[s].get(k)]
            rem = {src: (g[k] / b[k] if b.get(k) else None) for src, (g, b) in removed.items()}
            w.writerow({
                "rank": frank_final[k], "nameplate": names.get(k, k), "key": k,
                "score_pct": round(100 * final[k], 2), "volume_rank": irank[k],
                "volume_index_pct": round(100 * index[k], 2),
                "carmax_share_pct": round(100 * sh.get("carmax", {}).get(k, 0), 2), "carmax_rank": rk.get("carmax", {}).get(k),
                "carvana_share_pct": round(100 * sh.get("carvana", {}).get(k, 0), 2), "carvana_rank": rk.get("carvana", {}).get(k),
                "c1_share_pct": round(100 * sh.get("c1", {}).get(k, 0), 2), "c1_rank": rk.get("c1", {}).get(k),
                "ranks_min_max": f"{min(rs)}-{max(rs)}" if rs else "",
                "carmax_listings": cmx.get(k, 0), "carvana_listings": cvn.get(k, 0),
                "c1_listings_25mi": c1.get(k, 0), "c1_listings_50mi": c1_50.get(k) or "",
                "driveway_national": dw.get(k, ""), "carmax_new_14d": cmx_recent.get(k, 0),
                "carvana_new_72h": cvn_recent.get(k, 0), "carvana_pending": cvn_pend.get(k, 0),
                "carvana_pending_rate_pct": round(100 * cvn_pend.get(k, 0) / cvn[k], 1) if cvn.get(k) else "",
                "c1_recent_arrivals": c1_recent.get(k) or "",
                "flow_index_pct": round(100 * flow.get(k, 0), 2) if flow else "", "flow_rank": frank.get(k, ""),
                "carmax_removed_pct": round(100 * rem["carmax"], 1) if rem.get("carmax") is not None else "",
                "carvana_removed_pct": round(100 * rem["carvana"], 1) if rem.get("carvana") is not None else "",
                "iseecars_2025_rank": ISEECARS_2025.get(k, ""), "in_current_list": "yes" if k in CURRENT_10 else "",
                "top10_in_n_of_8": top10_count.get(k, 0),
            })

    # ---- model years for the top 10
    with open(out / "model_years.csv", "w", newline="") as f:
        w = csv.writer(f)
        yrs = list(range(2015, 2027))
        w.writerow(["nameplate"] + yrs)
        for k in top[:10]:
            tot = sum(v for y, v in years[k].items() if y in yrs) or 1
            w.writerow([names.get(k, k)] + [round(100 * years[k].get(y, 0) / tot, 1) for y in yrs])

    # ---- per-metro top 10
    with open(out / "metro_ranks.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["metro", "source", "rank", "nameplate", "listings", "share_pct"])
        for label, data in (("carmax", cmx_metro), ("capitalone_all_dealers_25mi", c1_metro)):
            for mid, cnt in sorted(data.items()):
                tot = sum(cnt.values()) or 1
                for i, (k, v) in enumerate(cnt.most_common(10), 1):
                    w.writerow([mid, label, i, names.get(k, k), v, round(100 * v / tot, 2)])

    # ---- rank of the top 20 nameplates inside each metro, all dealers (Capital One)
    with open(out / "metro_c1_rank_matrix.csv", "w", newline="") as f:
        w = csv.writer(f)
        mids = sorted(c1_metro)
        w.writerow(["nameplate"] + mids)
        mranks = {m: rank(dict(c1_metro[m])) for m in mids}
        for k in top[:20] + [x for x in CURRENT_10 if x not in top[:20]]:
            w.writerow([names.get(k, k)] + [mranks[m].get(k, "") for m in mids])

    # Model years: three years two apart (about 1, 3 and 5 years old, or older), chosen to hold
    # the most listings of the recommended models, provided every model has 100+ cars each year.
    year_options = []
    for y0 in range(2015, 2022):
        trio = (y0, y0 + 2, y0 + 4)
        total = sum(years[k].get(y, 0) for k in recommended for y in trio)
        fewest = min(years[k].get(y, 0) for k in recommended for y in trio) if recommended else 0
        year_options.append({"years": trio, "listings": total, "fewest_for_one_model": fewest})
    ok = [o for o in year_options if o["fewest_for_one_model"] >= 100]
    year_pick = max(ok, key=lambda o: o["listings"]) if ok else None
    with open(out / "model_year_options.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["years", "listings", "fewest_for_one_model", "chosen"])
        for o in year_options:
            w.writerow(["/".join(map(str, o["years"])), o["listings"], o["fewest_for_one_model"], "yes" if o is year_pick else ""])

    summary = {
        "date": a.date, "prev": a.prev,
        "listings": {"carmax": sum(cmx.values()), "carvana": sum(cvn.values()), "c1_25mi": sum(c1.values()),
                     "driveway_candidates": sum(dw.values())},
        "nameplates": len(keys), "top10": [names.get(k, k) for k in top[:10]],
        "recommended_5_of_8": [names.get(k, k) for k in recommended],
        "top10_count": {names.get(k, k): top10_count[k] for k in top[:16]},
        "scorings": list(scorings),
        "top10_by_scoring": {n: [names.get(k, k) for k in top10(sc)] for n, sc in scorings.items()},
        "model_years": year_pick,
        "flow_top10": [names.get(k, k) for k in sorted(flow, key=lambda k: -flow[k])[:10]] if flow else [],
        "top10_share_of_inventory_pct": round(100 * sum(index[k] for k in top[:10]), 1),
        "current10_ranks": {names.get(k, k): frank_final.get(k) for k in CURRENT_10},
        "volume_top10": [names.get(k, k) for k in sorted(index, key=lambda k: -index[k])[:10]],
        "carvana_pending_total": sum(cvn_pend.values()), "carvana_new_cars_dropped": cvn_new,
        "flow_sources": list(flow_parts),
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=1))
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    main()
