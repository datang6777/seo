#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p data
# 同一数据目录只允许一个执行进程；已在运行时直接退出，不重复启动
if ! .venv/bin/python - <<'PY'
import fcntl, sys
from app.config import get_settings
p = get_settings().data_dir / "worker.lock"
fh = open(p, "a+")
try:
    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
except OSError:
    sys.exit(1)
PY
then
  echo "执行进程已在运行，不再重复启动" >&2
  exit 1
fi
exec .venv/bin/python run_worker.py
