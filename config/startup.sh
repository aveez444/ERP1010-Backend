#!/bin/bash
set -e

echo "Installing/checking Playwright Chromium..."
python -m playwright install chromium

echo "Installing/checking Playwright system dependencies..."
python -m playwright install-deps chromium

echo "Running migrations..."
python manage.py migrate

echo "Starting Gunicorn..."
# Several workers x threads so users don't queue behind each other (the default was 1 worker = 1 request at a time).
# Tune per App Service size with the GUNICORN_WORKERS / GUNICORN_THREADS app settings (rule of thumb: workers = 2 x CPU + 1).
gunicorn config.wsgi:application --bind 0.0.0.0:8000 \
  --worker-class gthread \
  --workers "${GUNICORN_WORKERS:-3}" \
  --threads "${GUNICORN_THREADS:-4}" \
  --timeout 120 \
  --keep-alive 5 \
  --max-requests 1000 --max-requests-jitter 100