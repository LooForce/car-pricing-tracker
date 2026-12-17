"""One-off cleanup (Dec 17): CarMax listings saved under the wrong market.

Denver searches returned cars at stores in other states, and stores keep the market that
first saw them. For each CarMax store whose state differs from its market's state:
- if a market in the store's state has its own listings at that store, move the store and
  all its listings there (e.g. Henderson NV, first seen by the Denver search, goes to las);
- otherwise delete the store's listings and their price snapshots (never local to any market).
"""
import sqlite3
import sys

db = sys.argv[1] if len(sys.argv) > 1 else "data/pricing.db"
c = sqlite3.connect(db)
state_of = dict(c.execute("SELECT market_id, state FROM markets"))
moved = deleted = 0
for store_id, state in c.execute("SELECT store_id, state FROM stores WHERE dealer_group='KMX'").fetchall():
    bad = c.execute(
        "SELECT listing_id, market_id FROM listings WHERE store_id=?", (store_id,)).fetchall()
    bad = [(lid, m) for lid, m in bad if state_of.get(m) != state]
    if not bad:
        continue
    home = c.execute(
        """SELECT l.market_id FROM listings l JOIN markets m ON m.market_id=l.market_id
           WHERE l.store_id=? AND m.state=? GROUP BY 1 ORDER BY count(*) DESC LIMIT 1""",
        (store_id, state)).fetchone()
    ids = [lid for lid, _ in bad]
    q = ",".join("?" * len(ids))
    if home:
        c.execute(f"UPDATE listings SET market_id=? WHERE listing_id IN ({q})", [home[0], *ids])
        c.execute("UPDATE stores SET market_id=? WHERE store_id=?", (home[0], store_id))
        moved += len(ids)
    else:
        c.execute(f"DELETE FROM price_snapshots WHERE listing_id IN ({q})", ids)
        c.execute(f"DELETE FROM listings WHERE listing_id IN ({q})", ids)
        c.execute("DELETE FROM stores WHERE store_id=? AND NOT EXISTS "
                  "(SELECT 1 FROM listings WHERE store_id=?)", (store_id, store_id))
        deleted += len(ids)
c.commit()
print(f"moved {moved} listings to their home market, deleted {deleted} out-of-market listings")
