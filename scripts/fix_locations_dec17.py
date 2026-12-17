"""One-off cleanup (Dec 17) after the location audit.

1. Lithia Springs, GA dealers (CarMax, Ford, Nissan, VW) were matched as Lithia Motors via
   Capital One: delete those LAD listings.
2. CarMax stores well past 50 miles from a market center (carmax_exclude_stores in
   targets.yaml): delete their listings in that market.
"""
import sqlite3
import sys

import yaml

db = sys.argv[1] if len(sys.argv) > 1 else "data/pricing.db"
cfg = yaml.safe_load(open("config/targets.yaml"))
c = sqlite3.connect(db)


def drop(where: str, params=()) -> int:
    ids = [r[0] for r in c.execute(f"SELECT l.listing_id FROM listings l JOIN stores s USING(store_id) WHERE {where}", params)]
    if ids:
        q = ",".join("?" * len(ids))
        c.execute(f"DELETE FROM price_snapshots WHERE listing_id IN ({q})", ids)
        c.execute(f"DELETE FROM listings WHERE listing_id IN ({q})", ids)
    return len(ids)


n1 = drop("l.dealer_group='LAD' AND lower(s.name) LIKE '%lithia springs%'")
n2 = 0
for m in cfg["markets"]:
    for name in m.get("carmax_exclude_stores") or []:
        n2 += drop("l.dealer_group='KMX' AND l.market_id=? AND lower(s.name)=lower(?)", (m["id"], name))
c.execute("DELETE FROM stores WHERE NOT EXISTS (SELECT 1 FROM listings l WHERE l.store_id=stores.store_id)")
c.commit()
print(f"deleted {n1} Lithia Springs listings tagged LAD, {n2} CarMax listings beyond 50 miles")
