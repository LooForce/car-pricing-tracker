# Car pricing tracker

A daily, VIN-level scrape of used car listings for CarMax (KMX), AutoNation (AN), Lithia/Driveway (LAD) and Carvana (CVNA). It stores the listings in SQLite and compares like-for-like prices across the four groups.

All data comes from public, logged-out listing pages and NHTSA's free vPIC VIN decoder.

## How it works

```
config/targets.yaml ──► source adapters ──► raw JSON (data/raw, kept 30 days)
 (models, years,          carmax  (JSON API)            │
  markets, groups)        carvana (JSON API)            ▼
                          carscom (headless browser) ► SQLite data/pricing.db ──► reports/*.csv
                          autonation / driveway        ▲   vehicles · listings ·
                          (optional cross-checks)      │   price_snapshots · stores
                                                  NHTSA vPIC (new VINs only)
```

| Group | Source | Notes |
| --- | --- | --- |
| KMX | `carmax.com/cars/api/search/run` | No-haggle price. `shipping=0` keeps only cars at stores in the radius. robots.txt allows `/cars/api/`, so detail pages are never fetched. |
| CVNA | `apik.carvana.io/merch/search/api/v2/search` | One national inventory, so each model is searched once and copied into every market for comparison. The delivery fee is stored in `fees` when the payload has one. |
| LAD | driveway.com results page, loaded in headless Chromium | robots.txt allows `/shop`. The page's own search response is read. Inventory is national, so each car's market comes from its store's state. The store is identified by the dealer slug in the 360-spin image URL. `price` excludes doc fees, and the difference from `priceWithFees` goes in `fees`. |
| AN (and some LAD stores) | Capital One Auto Navigator city pages, `/cars/used-<year>-<make>-<model>/in-<city>-<st>` | These pages are allowed by robots.txt and server-rendered, with the listings embedded as JSON (VIN, dealer, city, state, price before and after fees, days in inventory). Each page has 21 cars and searches 25 miles, so the run also reads 1 to 4 suburb pages per market (`c1_suburbs` in `targets.yaml`). A car is kept only if it's within 50 miles of the center city, the same radius as CarMax. Each market runs as its own parallel GitHub job. Sellers are matched to groups by name. autonation.com itself returns 403 and disallows search in robots.txt. Cars.com challenges every automated visit, but its adapter is kept (`--sources carscom`). |

## Data model

- `vehicles` has one row per VIN, with fields decoded by NHTSA vPIC (year, make, model, trim, drivetrain, engine).
- `listings` has one row per VIN per dealer group. The same car seen on Cars.com and on AutoNation's own site is one listing, and `sources` records both.
- `price_snapshots` has one row per listing per run. Prices are never overwritten, which gives price-cut and days-on-market history.
- `stores`, `markets`, `target_models` and `scrape_runs` hold reference data and the run log.
- `views.sql` defines `v_latest`, `v_latest_by_market`, `v_like_for_like` (price index per group within each cell) and `v_price_history`.

A **like-for-like cell** is year + make + model + trim + drivetrain + market + mileage band (0-30k, 30-60k, 60-90k, 90k+). A cell is kept only when at least two groups compete in it.

## Run it

```bash
pip install -r requirements.txt
python -m playwright install chromium
export PYTHONPATH=src

python -m uct run --sources carmax --markets dfw --models 1   # small test
python -m uct run                                             # everything
python -m uct decode                                          # decode new VINs (run does this too)
python -m uct report                                          # writes reports/*.csv and summary.md
python -m pytest -q                                           # offline tests
```

Outputs in `reports/`:

- `like_for_like.csv`: per cell, each group's count, median price, median miles, and percentage gap to the cell median.
- `dealer_scorecard.csv`: each group's median gap across cells, and how often it is the cheapest.
- `price_cuts.csv`: the share of listings with a cut, and the average cut.
- `coverage.csv`: listings and VINs by group and market.

## Scheduling

- **GitHub Actions**: `.github/workflows/daily.yml` runs daily at 11:15 UTC and commits `data/pricing.db` and `reports/`. You can also start it by hand from the Actions tab, with optional source, market and model filters.
- **Local**: `scripts/run_daily.sh` runs the same thing from your own machine, and can be scheduled with cron. Use this if a site blocks GitHub's cloud IPs.

## Politeness and compliance

- One request at a time per site, with a 4 to 6 second gap, and one run a day.
- robots.txt is checked before every request. A disallowed path stops that source.
- Only logged-out, public pages are read. A 403, a challenge page or repeated 429s stops that source for the day and is logged in `scrape_runs`. The collector does not solve challenges or rotate proxies.
- Review each site's terms of use before scaled runs.

## Known gaps

- `config/targets.yaml` starts with a placeholder top-10 model list and candidate markets. Replace them with cited sources before the final run.
- AutoNation comes through an aggregator (Capital One Auto Navigator), so its prices are the ones the dealer syndicates. Its 50-mile reach is built from overlapping 25-mile city pages, using approximate suburb distances, so coverage near the edge of the circle is approximate.
- Driveway search gives only the store's state; each new dealer's city is read once from one of its vehicle pages (config/driveway_dealers.json) and mapped to a market with `driveway_city_markets`.
- Markets (Dec 18): Dallas, Houston, Atlanta, Phoenix, Miami, Tampa, Las Vegas, Los Angeles, Orlando, Washington DC (DC/MD/VA). Denver and Seattle were dropped (Dec 18), and SF Bay Area was tried and dropped the same day (no or thin Lithia/AutoNation overlap); their rows stay in the database as history.
- The response fields were taken from public documentation of these endpoints and are covered by offline tests. The first live run confirms them, and a parser fix can be replayed against the saved raw JSON.

## Dashboard

`python dashboard/build.py` writes `reports/dashboard.html`, one self-contained page built from the database. Open it in a browser to filter listings by dealer, market, model, year and mileage, compare like-for-like median prices across dealers, and download either view as CSV.

The workflow `.github/workflows/pages.yml` rebuilds the page after every successful daily scrape and serves it on GitHub Pages at https://looforce.github.io/car-pricing-tracker/ (the repo must be public, with Settings > Pages > Source set to "GitHub Actions").
