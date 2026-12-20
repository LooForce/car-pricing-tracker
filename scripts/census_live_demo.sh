#!/usr/bin/env bash
# Live demo: count every used car at CarMax in one metro, then rebuild the full ranking from
# the saved census. Takes about 2 minutes. Needs: pip install -r requirements.txt
set -euo pipefail
export PYTHONPATH=src
METRO=${1:-las}

echo "== 1. Count every used CarMax car in ${METRO} (one request every 4-6 s) =="
python -m uct.census.collect carmax --markets "$METRO" --date demo
python -m uct.census.peek census/data/demo/carmax.jsonl.gz --market "$METRO"

echo
echo "== 2. Rebuild the ranking from the saved census (all sources, removals included) =="
python -m uct.census.analyze --date "${CENSUS_DATE:-2026-12-20}" --prev "${CENSUS_PREV:-2026-12-19}" >/dev/null
python - <<'PY'
import csv
rows = list(csv.DictReader(open("census/report/ranking.csv")))
print(f"{'#':>3}  {'Nameplate':<26}{'Score %':>8}{'Stock':>7}{'Move':>6}{'CarMax':>8}{'Carvana':>9}{'All dlrs':>9}")
for r in rows[:15]:
    print(f"{r['rank']:>3}  {r['nameplate']:<26}{r['score_pct']:>8}{r['volume_rank']:>7}{r['flow_rank']:>6}"
          f"{r['carmax_rank']:>8}{r['carvana_rank']:>9}{r['c1_rank']:>9}")
PY
