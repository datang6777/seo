#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
if pgrep -f "^$(pwd)/.venv/bin/python run_web.py$" >/dev/null 2>&1 || pgrep -f "^\.venv/bin/python run_web\.py$" >/dev/null 2>&1; then
  echo "网站进程已在运行，不再重复启动" >&2
  exit 1
fi
exec .venv/bin/python run_web.py
