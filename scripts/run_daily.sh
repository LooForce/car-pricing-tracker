#!/usr/bin/env bash
# Daily Cars.com scrape (AutoNation and Lithia stores) from this computer. A home connection
# isn't blocked the way GitHub's cloud runners are. CarMax and Carvana run in GitHub Actions
# at 11:15 UTC; this should run after that, so it starts from the newest database.
#
# Schedule with cron (crontab -e), for example 8:00 AM local time:
#   0 8 * * * /path/to/car-pricing-tracker/scripts/run_daily.sh >> ~/Library/Logs/car-pricing.log 2>&1
set -euo pipefail
cd "$(dirname "$0")/.."
export PATH="/usr/local/bin:/opt/homebrew/bin:$PATH"
[ -d .venv ] || { python3 -m venv .venv; .venv/bin/pip install -q -r requirements.txt; .venv/bin/python -m playwright install chromium; }
git pull -q --rebase
export PYTHONPATH=src
.venv/bin/python -m uct run --sources "${UCT_SOURCES:-carscom}" "$@"
.venv/bin/python -m uct report
git add data/pricing.db reports/
git diff --cached --quiet || git commit -q -m "Local Cars.com scrape $(date +%F)"
git push -q
