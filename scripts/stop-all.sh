#!/usr/bin/env bash
set -euo pipefail
pkill -f "/workspace/seo-site/.venv/bin/python run_web.py" 2>/dev/null || true
pkill -f "/workspace/seo-site/.venv/bin/python run_worker.py" 2>/dev/null || true
pkill -f "/workspace/seo-site/run_web.py" 2>/dev/null || true
pkill -f "/workspace/seo-site/run_worker.py" 2>/dev/null || true
echo "stopped"
