#!/bin/bash

set -e

echo "========================================"
echo "Starting APOCORP Backend"
echo "========================================"

# Store Playwright browsers in persistent Azure storage
export PLAYWRIGHT_BROWSERS_PATH=/home/site/playwright-browsers

echo "Checking/installing Playwright Chromium..."

if [ ! -d "$PLAYWRIGHT_BROWSERS_PATH/chromium-1181" ]; then
    echo "Chromium not found. Installing..."
    python -m playwright install chromium
else
    echo "Chromium already exists. Skipping download."
fi

echo "Running migrations..."

python manage.py migrate

echo "Starting Gunicorn..."

exec gunicorn config.wsgi:application --bind 0.0.0.0:8000