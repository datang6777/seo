#!/usr/bin/env bash
set -euo pipefail
# 按进程的工作目录匹配本项目的网站和执行进程（含子进程），不影响其他项目
for pid in $(pgrep -f "python run_(web|worker)\.py" || true); do
  cwd=$(readlink "/proc/$pid/cwd" 2>/dev/null || true)
  if [[ "$cwd" == "/workspace/seo-site" ]]; then
    kill -TERM "$pid" 2>/dev/null || true
  fi
done
sleep 2
for pid in $(pgrep -f "python run_(web|worker)\.py" || true); do
  cwd=$(readlink "/proc/$pid/cwd" 2>/dev/null || true)
  if [[ "$cwd" == "/workspace/seo-site" ]]; then
    kill -KILL "$pid" 2>/dev/null || true
  fi
done
echo stopped
