#!/usr/bin/env python3
"""把一个已注册账号标记为内部账号（或取消）。

用法：
  .venv/bin/python scripts/set-internal-user.py <用户名>          # 标记为内部账号
  .venv/bin/python scripts/set-internal-user.py <用户名> --off    # 取消内部账号

内部账号可以看到没有归属用户的旧检测记录，以及没有登记人的站点的定时巡检结果。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db import connect, init_db  # noqa: E402


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    username = sys.argv[1]
    value = 0 if "--off" in sys.argv[2:] else 1
    init_db()
    with connect() as conn:
        cur = conn.execute("UPDATE users SET is_internal = ? WHERE username = ?", (value, username))
    if cur.rowcount != 1:
        print("没有找到该用户名")
        return 1
    print(f"{username} 内部账号 = {'是' if value else '否'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
