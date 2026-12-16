#!/usr/bin/env bash
set -euo pipefail
pkill -9 -f "/workspace/seo-site/.venv/bin/python run_web.py" 2>/dev/null || true
pkill -9 -f "/workspace/seo-site/.venv/bin/python run_worker.py" 2>/dev/null || true
pkill -9 -f "/workspace/seo-site/run_web.py" 2>/dev/null || true
pkill -9 -f "/workspace/seo-site/run_worker.py" 2>/dev/null || true
sleep 1
echo stopped
