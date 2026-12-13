#!/usr/bin/env bash
# Run the daily scrape from this computer (a home connection is less likely to be blocked
# than a cloud runner). Schedule with cron, for example:
#   15 6 * * * /path/to/car-pricing-tracker/scripts/run_daily.sh >> /tmp/uct.log 2>&1
set -euo pipefail
cd "$(dirname "$0")/.."
[ -d .venv ] || { python3 -m venv .venv; .venv/bin/pip install -q -r requirements.txt; .venv/bin/python -m playwright install chromium; }
export PYTHONPATH=src
.venv/bin/python -m uct run "$@"
.venv/bin/python -m uct report
git add data/pricing.db reports/ && git commit -q -m "Local scrape $(date +%F)" && git push -q || true
