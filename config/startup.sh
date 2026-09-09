#!/bin/bash
set -e

# echo "Installing/checking Playwright Chromium..."
# python -m playwright install chromium

# echo "Installing/checking Playwright system dependencies..."
# python -m playwright install-deps chromium

echo "Running migrations..."
python manage.py migrate

echo "Starting Gunicorn..."
gunicorn config.wsgi:application --bind 0.0.0.0:8000