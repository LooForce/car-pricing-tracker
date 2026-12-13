-- Analysis views. Rebuilt on every connect, so they can be edited freely.

DROP VIEW IF EXISTS v_latest;
CREATE VIEW v_latest AS
WITH ranked AS (
    SELECT s.*, ROW_NUMBER() OVER (
        PARTITION BY s.listing_id ORDER BY s.scraped_at DESC,
        CASE s.source WHEN 'carmax' THEN 0 WHEN 'carvana' THEN 0
                      WHEN 'autonation' THEN 0 WHEN 'driveway' THEN 0 ELSE 1 END
    ) AS rn
    FROM price_snapshots s
    WHERE s.price IS NOT NULL AND (s.flags IS NULL OR s.flags NOT LIKE '%no_price%')
)
SELECT
    l.listing_id, l.vin, l.dealer_group, l.market_id, l.store_id, st.name AS store_name, st.state AS store_state,
    COALESCE(v.year, 0)                         AS year,
    COALESCE(v.make, v.listed_make)             AS make,
    COALESCE(v.model, v.listed_model)           AS model,
    COALESCE(NULLIF(v.trim_key, ''), LOWER(TRIM(COALESCE(v.trim, ''))))  AS trim_key,
    CASE WHEN v.drive_type IS NULL OR v.drive_type = '' THEN ''
         WHEN v.drive_type LIKE '%4WD%' OR v.drive_type LIKE '%AWD%' OR v.drive_type LIKE '%4x4%' THEN '4wd/awd'
         ELSE '2wd' END                         AS drive_type,
    r.price, r.mileage, r.fees, r.price + COALESCE(r.fees, 0) AS all_in_price,
    CASE WHEN r.mileage IS NULL THEN 'unknown'
         WHEN r.mileage < 30000 THEN '0-30k'
         WHEN r.mileage < 60000 THEN '30-60k'
         WHEN r.mileage < 90000 THEN '60-90k'
         ELSE '90k+' END                        AS mileage_band,
    r.scrape_date, l.first_seen, l.last_seen, l.sources
FROM ranked r
JOIN listings l ON l.listing_id = r.listing_id
JOIN vehicles v ON v.vin = l.vin
JOIN stores st ON st.store_id = l.store_id
WHERE r.rn = 1
  AND l.last_seen >= (SELECT DATE(MAX(scraped_at), '-1 day') FROM price_snapshots);

-- National sources get a market here. Carvana ships anywhere, so each Carvana car sits in
-- every market. Driveway (Lithia) cars are placed in the markets in their store's state.
DROP VIEW IF EXISTS v_latest_by_market;
CREATE VIEW v_latest_by_market AS
SELECT listing_id, vin, dealer_group, market_id, store_id, store_name, year, make, model,
       trim_key, drive_type, price, mileage, fees, all_in_price, mileage_band, scrape_date,
       first_seen, last_seen, sources
FROM v_latest WHERE dealer_group IS NOT 'CVNA' AND market_id IS NOT NULL
UNION ALL
SELECT x.listing_id, x.vin, x.dealer_group, m.market_id, x.store_id, x.store_name, x.year,
       x.make, x.model, x.trim_key, x.drive_type, x.price, x.mileage, x.fees,
       x.all_in_price, x.mileage_band, x.scrape_date, x.first_seen, x.last_seen, x.sources
FROM v_latest x JOIN markets m
  ON x.dealer_group = 'CVNA' OR (x.market_id IS NULL AND x.store_state = m.state);

-- Like-for-like cells: same year, make, model, trim and drivetrain, in the same market and
-- mileage band. Only cells where at least two public dealer groups compete are kept.
DROP VIEW IF EXISTS v_like_for_like;
CREATE VIEW v_like_for_like AS
WITH cell AS (
    SELECT market_id, year, make, model, trim_key, drive_type, mileage_band, dealer_group,
           COUNT(*) AS n, AVG(price) AS avg_price, MIN(price) AS min_price,
           MAX(price) AS max_price, AVG(mileage) AS avg_miles
    FROM v_latest_by_market
    WHERE dealer_group IS NOT NULL
    GROUP BY 1,2,3,4,5,6,7,8
),
competing AS (
    SELECT market_id, year, make, model, trim_key, drive_type, mileage_band
    FROM cell GROUP BY 1,2,3,4,5,6,7 HAVING COUNT(DISTINCT dealer_group) >= 2
)
SELECT c.*, ROUND(c.avg_price / AVG(c.avg_price) OVER (
           PARTITION BY c.market_id, c.year, c.make, c.model, c.trim_key, c.drive_type, c.mileage_band
       ), 4) AS price_index   -- 1.00 = the cell's average across dealer groups
FROM cell c JOIN competing USING (market_id, year, make, model, trim_key, drive_type, mileage_band);

-- Price history per listing: how often and how much each dealer cuts.
DROP VIEW IF EXISTS v_price_history;
CREATE VIEW v_price_history AS
WITH daily AS (
    SELECT listing_id, scrape_date, MIN(price) AS price
    FROM price_snapshots WHERE price IS NOT NULL GROUP BY 1, 2
),
seq AS (
    SELECT listing_id, scrape_date, price,
           LAG(price) OVER (PARTITION BY listing_id ORDER BY scrape_date) AS prev_price
    FROM daily
)
SELECT l.dealer_group, l.market_id, s.listing_id, l.vin,
       MIN(s.scrape_date) AS first_date, MAX(s.scrape_date) AS last_date,
       COUNT(*) AS days_observed,
       SUM(CASE WHEN s.price < s.prev_price THEN 1 ELSE 0 END) AS price_cuts,
       SUM(CASE WHEN s.price < s.prev_price THEN s.prev_price - s.price ELSE 0 END) AS total_cut,
       JULIANDAY(MAX(s.scrape_date)) - JULIANDAY(MIN(s.scrape_date)) AS days_listed
FROM seq s JOIN listings l USING (listing_id)
GROUP BY l.dealer_group, l.market_id, s.listing_id, l.vin;
