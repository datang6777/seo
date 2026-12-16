from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from .config import Settings, get_settings

_local = threading.local()

SCHEMA = """
CREATE TABLE IF NOT EXISTS sites (
  id TEXT PRIMARY KEY,
  project_code TEXT NOT NULL DEFAULT '',
  name TEXT NOT NULL,
  url TEXT NOT NULL,
  environment TEXT NOT NULL DEFAULT '正式',
  monitor_enabled INTEGER NOT NULL DEFAULT 0,
  monitor_interval_hours INTEGER NOT NULL DEFAULT 168,
  next_run_at TEXT,
  baseline_task_id TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
  id TEXT PRIMARY KEY,
  site_id TEXT,
  url TEXT NOT NULL,
  normalized_host TEXT NOT NULL,
  source TEXT NOT NULL,
  status TEXT NOT NULL,
  stage TEXT NOT NULL DEFAULT 'queued',
  priority INTEGER NOT NULL DEFAULT 100,
  error_message TEXT,
  health_score INTEGER,
  scores_json TEXT,
  findings_json TEXT,
  meta_json TEXT,
  compare_json TEXT,
  created_at TEXT NOT NULL,
  started_at TEXT,
  finished_at TEXT,
  heartbeat_at TEXT,
  FOREIGN KEY(site_id) REFERENCES sites(id)
);

CREATE INDEX IF NOT EXISTS idx_tasks_status_priority ON tasks(status, priority, created_at);
CREATE INDEX IF NOT EXISTS idx_tasks_host_status ON tasks(normalized_host, status);
CREATE INDEX IF NOT EXISTS idx_sites_next_run ON sites(monitor_enabled, next_run_at);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def connect(settings: Optional[Settings] = None) -> sqlite3.Connection:
    settings = settings or get_settings()
    settings.ensure_dirs()
    conn = sqlite3.connect(str(settings.db_path), timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


EXTRA_SCHEMA = """
CREATE TABLE IF NOT EXISTS finding_marks (
  id TEXT PRIMARY KEY,
  site_key TEXT NOT NULL,
  issue_key TEXT NOT NULL,
  title TEXT NOT NULL DEFAULT '',
  category TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'pending',
  verify_status TEXT NOT NULL DEFAULT '',
  marked_by TEXT,
  last_task_id TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(site_key, issue_key)
);
CREATE TABLE IF NOT EXISTS login_failures (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  username TEXT NOT NULL,
  ip TEXT NOT NULL DEFAULT '',
  failed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_login_failures ON login_failures(username, ip, failed_at);
"""

AUTH_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id TEXT PRIMARY KEY,
  username TEXT NOT NULL UNIQUE,
  password_hash TEXT NOT NULL,
  is_internal INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
  token_hash TEXT PRIMARY KEY,
  user_id TEXT NOT NULL,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL
);
"""


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def init_db(settings: Optional[Settings] = None) -> None:
    settings = settings or get_settings()
    with connect(settings) as conn:
        conn.executescript(SCHEMA)
        conn.executescript(AUTH_SCHEMA)
        # 旧库平滑加列；旧任务 owner_user_id 为空，表示没有归属用户
        if "owner_user_id" not in _columns(conn, "tasks"):
            conn.execute("ALTER TABLE tasks ADD COLUMN owner_user_id TEXT")
        if "owner_user_id" not in _columns(conn, "sites"):
            conn.execute("ALTER TABLE sites ADD COLUMN owner_user_id TEXT")
        # 快速/全量模式；旧任务默认 full
        if "mode" not in _columns(conn, "tasks"):
            conn.execute("ALTER TABLE tasks ADD COLUMN mode TEXT NOT NULL DEFAULT 'full'")
        if "cached_from_task_id" not in _columns(conn, "tasks"):
            conn.execute("ALTER TABLE tasks ADD COLUMN cached_from_task_id TEXT")
        conn.executescript(EXTRA_SCHEMA)
        init_feature_schema(conn)
        conn.commit()


@contextmanager
def db_session(settings: Optional[Settings] = None) -> Iterator[sqlite3.Connection]:
    conn = connect(settings)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def row_to_dict(row: Optional[sqlite3.Row]) -> Optional[dict[str, Any]]:
    if row is None:
        return None
    return {k: row[k] for k in row.keys()}


def loads_json(value: Optional[str], default: Any = None) -> Any:
    if not value:
        return default
    return json.loads(value)


def dumps_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


# ---- sites ----

def list_sites(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT s.*,
          (SELECT health_score FROM tasks t
           WHERE t.site_id = s.id AND t.status = 'completed'
           ORDER BY t.finished_at DESC LIMIT 1) AS last_health_score,
          (SELECT finished_at FROM tasks t
           WHERE t.site_id = s.id AND t.status = 'completed'
           ORDER BY t.finished_at DESC LIMIT 1) AS last_finished_at
        FROM sites s
        ORDER BY s.updated_at DESC
        """
    ).fetchall()
    return [row_to_dict(r) for r in rows]  # type: ignore


def get_site(conn: sqlite3.Connection, site_id: str) -> Optional[dict[str, Any]]:
    return row_to_dict(conn.execute("SELECT * FROM sites WHERE id = ?", (site_id,)).fetchone())


def get_site_by_url(conn: sqlite3.Connection, url: str) -> Optional[dict[str, Any]]:
    return row_to_dict(conn.execute("SELECT * FROM sites WHERE url = ?", (url,)).fetchone())


def upsert_site(
    conn: sqlite3.Connection,
    *,
    project_code: str,
    name: str,
    url: str,
    environment: str,
    monitor_enabled: bool,
    monitor_interval_hours: int,
    site_id: Optional[str] = None,
) -> dict[str, Any]:
    ts = now_iso()
    if site_id:
        conn.execute(
            """
            UPDATE sites SET project_code=?, name=?, url=?, environment=?,
              monitor_enabled=?, monitor_interval_hours=?, updated_at=?
            WHERE id=?
            """,
            (
                project_code,
                name,
                url,
                environment,
                1 if monitor_enabled else 0,
                monitor_interval_hours,
                ts,
                site_id,
            ),
        )
        site = get_site(conn, site_id)
        assert site
        return site
    sid = new_id("site")
    next_run = ts if monitor_enabled else None
    conn.execute(
        """
        INSERT INTO sites(id, project_code, name, url, environment, monitor_enabled,
          monitor_interval_hours, next_run_at, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            sid,
            project_code,
            name,
            url,
            environment,
            1 if monitor_enabled else 0,
            monitor_interval_hours,
            next_run,
            ts,
            ts,
        ),
    )
    site = get_site(conn, sid)
    assert site
    return site


# ---- tasks ----

ACTIVE_STATUSES = ("queued", "running")


def begin_immediate(conn: sqlite3.Connection) -> None:
    """开始写事务，使「查同站点未完成任务 + 写入新任务」成为一个原子操作。"""
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")


def find_active_task_for_host(
    conn: sqlite3.Connection, normalized_host: str, mode: Optional[str] = None
) -> Optional[dict[str, Any]]:
    if mode:
        return row_to_dict(
            conn.execute(
                """
                SELECT * FROM tasks
                WHERE normalized_host = ? AND status IN ('queued', 'running')
                  AND COALESCE(mode, 'full') = ?
                ORDER BY CASE source WHEN 'manual' THEN 0 ELSE 1 END, created_at
                LIMIT 1
                """,
                (normalized_host, mode),
            ).fetchone()
        )
    return row_to_dict(
        conn.execute(
            """
            SELECT * FROM tasks
            WHERE normalized_host = ? AND status IN ('queued', 'running')
            ORDER BY CASE source WHEN 'manual' THEN 0 ELSE 1 END, created_at
            LIMIT 1
            """,
            (normalized_host,),
        ).fetchone()
    )


def find_recent_completed(
    conn: sqlite3.Connection, url: str, mode: str, within_hours: float
) -> Optional[dict[str, Any]]:
    """结果缓存：找时间窗内同网址+同模式的最近完成任务。"""
    if within_hours <= 0:
        return None
    from datetime import timedelta

    cutoff = (datetime.now().astimezone() - timedelta(hours=within_hours)).isoformat(timespec="seconds")
    return row_to_dict(
        conn.execute(
            """
            SELECT * FROM tasks
            WHERE url = ? AND COALESCE(mode, 'full') = ? AND status = 'completed'
              AND finished_at >= ?
            ORDER BY finished_at DESC LIMIT 1
            """,
            (url, mode, cutoff),
        ).fetchone()
    )


def count_queued(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COUNT(*) AS c FROM tasks WHERE status = 'queued'").fetchone()
    return int(row["c"]) if row else 0


def create_task(
    conn: sqlite3.Connection,
    *,
    url: str,
    normalized_host: str,
    source: str,
    site_id: Optional[str] = None,
    owner_user_id: Optional[str] = None,
    mode: str = "full",
) -> dict[str, Any]:
    tid = new_id("task")
    ts = now_iso()
    priority = 10 if source == "manual" else 100
    mode = mode if mode in ("quick", "full") else "full"
    conn.execute(
        """
        INSERT INTO tasks(id, site_id, url, normalized_host, source, status, stage, priority, created_at, owner_user_id, mode)
        VALUES (?, ?, ?, ?, ?, 'queued', 'queued', ?, ?, ?, ?)
        """,
        (tid, site_id, url, normalized_host, source, priority, ts, owner_user_id, mode),
    )
    task = get_task(conn, tid)
    assert task
    return task


def get_task(conn: sqlite3.Connection, task_id: str) -> Optional[dict[str, Any]]:
    return row_to_dict(conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone())


def list_tasks(conn: sqlite3.Connection, limit: int = 100) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT t.*, s.name AS site_name, s.project_code
        FROM tasks t
        LEFT JOIN sites s ON s.id = t.site_id
        ORDER BY t.created_at DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    return [row_to_dict(r) for r in rows]  # type: ignore


def queue_position(conn: sqlite3.Connection, task_id: str) -> int:
    task = get_task(conn, task_id)
    if not task or task["status"] != "queued":
        return 0
    row = conn.execute(
        """
        SELECT COUNT(*) AS c FROM tasks
        WHERE status = 'queued'
          AND (
            priority < ?
            OR (priority = ? AND created_at < ?)
            OR (priority = ? AND created_at = ? AND id < ?)
          )
        """,
        (
            task["priority"],
            task["priority"],
            task["created_at"],
            task["priority"],
            task["created_at"],
            task["id"],
        ),
    ).fetchone()
    return int(row["c"]) if row else 0


def claim_next_task(conn: sqlite3.Connection, max_running: int = 1) -> Optional[dict[str, Any]]:
    """Atomically claim one queued task.

    全局并发上限 max_running：执行中任务数达到上限时不再领取。
    """
    max_running = max(1, int(max_running or 1))
    conn.execute("BEGIN IMMEDIATE")
    try:
        running = conn.execute("SELECT COUNT(*) AS c FROM tasks WHERE status = 'running'").fetchone()
        if running and int(running["c"]) >= max_running:
            conn.execute("COMMIT")
            return None
        row = conn.execute(
            """
            SELECT id FROM tasks
            WHERE status = 'queued'
            ORDER BY priority ASC, created_at ASC
            LIMIT 1
            """
        ).fetchone()
        if not row:
            conn.execute("COMMIT")
            return None
        tid = row["id"]
        ts = now_iso()
        cur = conn.execute(
            """
            UPDATE tasks
            SET status = 'running', stage = 'fetch', started_at = ?, heartbeat_at = ?
            WHERE id = ? AND status = 'queued'
            """,
            (ts, ts, tid),
        )
        if cur.rowcount != 1:
            conn.execute("COMMIT")
            return None
        conn.execute("COMMIT")
        return get_task(conn, tid)
    except Exception:
        conn.execute("ROLLBACK")
        raise


def touch_heartbeat(conn: sqlite3.Connection, task_id: str, stage: Optional[str] = None) -> None:
    ts = now_iso()
    if stage:
        conn.execute(
            "UPDATE tasks SET heartbeat_at = ?, stage = ? WHERE id = ?",
            (ts, stage, task_id),
        )
    else:
        conn.execute("UPDATE tasks SET heartbeat_at = ? WHERE id = ?", (ts, task_id))


def fail_task(conn: sqlite3.Connection, task_id: str, reason: str, stage: Optional[str] = None) -> None:
    ts = now_iso()
    conn.execute(
        """
        UPDATE tasks
        SET status = 'failed', error_message = ?, finished_at = ?, heartbeat_at = ?,
            stage = COALESCE(?, stage)
        WHERE id = ? AND status IN ('queued', 'running')
        """,
        (reason[:2000], ts, ts, stage, task_id),
    )


def complete_task(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    health_score: int,
    scores: dict[str, Any],
    findings: list[dict[str, Any]],
    meta: dict[str, Any],
    compare: Optional[dict[str, Any]] = None,
) -> None:
    ts = now_iso()
    conn.execute(
        """
        UPDATE tasks
        SET status = 'completed', stage = 'completed', finished_at = ?, heartbeat_at = ?,
            health_score = ?, scores_json = ?, findings_json = ?, meta_json = ?, compare_json = ?,
            error_message = NULL
        WHERE id = ? AND status = 'running'
        """,
        (
            ts,
            ts,
            health_score,
            dumps_json(scores),
            dumps_json(findings),
            dumps_json(meta),
            dumps_json(compare) if compare is not None else None,
            task_id,
        ),
    )


def fail_stale_running(conn: sqlite3.Connection, heartbeat_timeout_sec: int) -> int:
    """Mark running tasks without heartbeat as failed. Returns count."""
    rows = conn.execute(
        "SELECT id, heartbeat_at, started_at FROM tasks WHERE status = 'running'"
    ).fetchall()
    count = 0
    now = time.time()
    for row in rows:
        hb = row["heartbeat_at"] or row["started_at"]
        if not hb:
            continue
        try:
            hb_ts = datetime.fromisoformat(hb).timestamp()
        except ValueError:
            hb_ts = 0
        if now - hb_ts > heartbeat_timeout_sec:
            fail_task(conn, row["id"], "执行中断：心跳超时，不自动重跑", stage="failed")
            count += 1
    return count


def due_monitor_sites(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    ts = now_iso()
    rows = conn.execute(
        """
        SELECT * FROM sites
        WHERE monitor_enabled = 1
          AND (next_run_at IS NULL OR next_run_at <= ?)
        ORDER BY next_run_at ASC
        """,
        (ts,),
    ).fetchall()
    return [row_to_dict(r) for r in rows]  # type: ignore


def bump_site_next_run(conn: sqlite3.Connection, site_id: str, interval_hours: int) -> None:
    # next run = now + interval
    from datetime import timedelta

    nxt = (datetime.now().astimezone() + timedelta(hours=interval_hours)).isoformat(timespec="seconds")
    conn.execute(
        "UPDATE sites SET next_run_at = ?, updated_at = ? WHERE id = ?",
        (nxt, now_iso(), site_id),
    )


def set_site_baseline(conn: sqlite3.Connection, site_id: str, task_id: str) -> None:
    conn.execute(
        "UPDATE sites SET baseline_task_id = ?, updated_at = ? WHERE id = ?",
        (task_id, now_iso(), site_id),
    )


def latest_completed_for_site(conn: sqlite3.Connection, site_id: str, before_task_id: Optional[str] = None) -> Optional[dict[str, Any]]:
    if before_task_id:
        return row_to_dict(
            conn.execute(
                """
                SELECT * FROM tasks
                WHERE site_id = ? AND status = 'completed' AND id != ?
                ORDER BY finished_at DESC LIMIT 1
                """,
                (site_id, before_task_id),
            ).fetchone()
        )
    return row_to_dict(
        conn.execute(
            """
            SELECT * FROM tasks
            WHERE site_id = ? AND status = 'completed'
            ORDER BY finished_at DESC LIMIT 1
            """,
            (site_id,),
        ).fetchone()
    )


# ---- 问题闭环标记 ----

MARK_STATUSES = ("pending", "fixed", "ignored")


def site_key_for_task(task: dict[str, Any]) -> str:
    return task.get("site_id") or task.get("normalized_host") or ""


def upsert_finding_mark(
    conn: sqlite3.Connection,
    *,
    site_key: str,
    issue_key: str,
    title: str,
    category: str,
    status: str,
    marked_by: Optional[str],
    last_task_id: Optional[str],
) -> dict[str, Any]:
    if status not in MARK_STATUSES:
        status = "pending"
    ts = now_iso()
    conn.execute(
        """
        INSERT INTO finding_marks(id, site_key, issue_key, title, category, status, verify_status,
          marked_by, last_task_id, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, '', ?, ?, ?, ?)
        ON CONFLICT(site_key, issue_key) DO UPDATE SET
          title=excluded.title, category=excluded.category, status=excluded.status,
          verify_status='', marked_by=excluded.marked_by,
          last_task_id=excluded.last_task_id, updated_at=excluded.updated_at
        """,
        (new_id("mark"), site_key, issue_key, title, category, status, marked_by, last_task_id, ts, ts),
    )
    return row_to_dict(
        conn.execute(
            "SELECT * FROM finding_marks WHERE site_key = ? AND issue_key = ?", (site_key, issue_key)
        ).fetchone()
    )  # type: ignore


def list_finding_marks(conn: sqlite3.Connection, site_key: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM finding_marks WHERE site_key = ? ORDER BY updated_at DESC", (site_key,)
    ).fetchall()
    return [row_to_dict(r) for r in rows]  # type: ignore


def update_mark_verify(
    conn: sqlite3.Connection, site_key: str, present_issue_keys: set[str], task_id: str
) -> None:
    """新审计完成后核对已标记修复的问题：仍出现=未真修复，已消失=已确认修复。"""
    for mark in list_finding_marks(conn, site_key):
        if mark.get("status") != "fixed":
            continue
        verify = "not_fixed" if mark["issue_key"] in present_issue_keys else "confirmed_fixed"
        conn.execute(
            "UPDATE finding_marks SET verify_status = ?, last_task_id = ?, updated_at = ? WHERE id = ?",
            (verify, task_id, now_iso(), mark["id"]),
        )


# ---- 登录失败限速 ----

def record_login_failure(conn: sqlite3.Connection, username: str, ip: str) -> None:
    conn.execute(
        "INSERT INTO login_failures(username, ip, failed_at) VALUES (?, ?, ?)",
        (username, ip or "", now_iso()),
    )


def login_failure_count(
    conn: sqlite3.Connection, username: str, ip: str, window_minutes: int
) -> int:
    from datetime import timedelta

    cutoff = (datetime.now().astimezone() - timedelta(minutes=max(1, window_minutes))).isoformat(timespec="seconds")
    row = conn.execute(
        """
        SELECT COUNT(*) AS c FROM login_failures
        WHERE failed_at >= ? AND (username = ? OR (ip != '' AND ip = ?))
        """,
        (cutoff, username, ip or ""),
    ).fetchone()
    return int(row["c"]) if row else 0


def clear_login_failures(conn: sqlite3.Connection, username: str, ip: str) -> None:
    conn.execute(
        "DELETE FROM login_failures WHERE username = ? OR (ip != '' AND ip = ?)",
        (username, ip or ""),
    )


# ---- 关键词排名 / 收录监控 / 分享链接 / 外链报告 ----

FEATURE_SCHEMA = """
CREATE TABLE IF NOT EXISTS keywords (
  id TEXT PRIMARY KEY,
  site_id TEXT NOT NULL,
  keyword TEXT NOT NULL,
  engine TEXT NOT NULL DEFAULT 'google',
  target_url TEXT NOT NULL DEFAULT '',
  enabled INTEGER NOT NULL DEFAULT 1,
  interval_hours INTEGER NOT NULL DEFAULT 24,
  next_run_at TEXT,
  created_by TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(site_id, keyword, engine)
);
CREATE TABLE IF NOT EXISTS rank_history (
  id TEXT PRIMARY KEY,
  keyword_id TEXT NOT NULL,
  site_id TEXT NOT NULL,
  keyword TEXT NOT NULL,
  engine TEXT NOT NULL,
  position INTEGER,
  found_url TEXT NOT NULL DEFAULT '',
  source TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'ok',
  note TEXT NOT NULL DEFAULT '',
  checked_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rank_kw_time ON rank_history(keyword_id, checked_at);
CREATE TABLE IF NOT EXISTS index_history (
  id TEXT PRIMARY KEY,
  site_id TEXT NOT NULL,
  engine TEXT NOT NULL,
  indexed_count INTEGER,
  source TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'ok',
  note TEXT NOT NULL DEFAULT '',
  checked_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_index_site_time ON index_history(site_id, engine, checked_at);
CREATE TABLE IF NOT EXISTS share_links (
  id TEXT PRIMARY KEY,
  task_id TEXT NOT NULL,
  token_hash TEXT NOT NULL UNIQUE,
  created_by TEXT,
  expires_at TEXT NOT NULL,
  revoked_at TEXT,
  view_count INTEGER NOT NULL DEFAULT 0,
  last_viewed_at TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_share_task ON share_links(task_id, created_at);
CREATE TABLE IF NOT EXISTS link_reports (
  id TEXT PRIMARY KEY,
  site_id TEXT,
  url TEXT NOT NULL,
  host TEXT NOT NULL DEFAULT '',
  data_json TEXT NOT NULL DEFAULT '{}',
  created_by TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_link_reports_site ON link_reports(site_id, created_at);
"""


def init_feature_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(FEATURE_SCHEMA)


# ---- keywords ----

def add_keyword(conn, *, site_id, keyword, engine="google", target_url="", interval_hours=24, created_by=None):
    engine = engine if engine in ("google", "baidu") else "google"
    ts = now_iso()
    conn.execute(
        """
        INSERT INTO keywords(id, site_id, keyword, engine, target_url, enabled, interval_hours,
          next_run_at, created_by, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?)
        ON CONFLICT(site_id, keyword, engine) DO UPDATE SET
          target_url=excluded.target_url, enabled=1,
          interval_hours=excluded.interval_hours, updated_at=excluded.updated_at
        """,
        (new_id("kw"), site_id, keyword.strip(), engine, (target_url or "").strip(),
         max(1, int(interval_hours or 24)), ts, created_by, ts, ts),
    )
    return row_to_dict(conn.execute(
        "SELECT * FROM keywords WHERE site_id=? AND keyword=? AND engine=?",
        (site_id, keyword.strip(), engine)).fetchone())


def list_keywords(conn, site_id):
    rows = conn.execute(
        """
        SELECT k.*,
          (SELECT position FROM rank_history r WHERE r.keyword_id=k.id AND r.status='ok'
           ORDER BY r.checked_at DESC LIMIT 1) AS last_position,
          (SELECT checked_at FROM rank_history r WHERE r.keyword_id=k.id
           ORDER BY r.checked_at DESC LIMIT 1) AS last_checked_at,
          (SELECT status FROM rank_history r WHERE r.keyword_id=k.id
           ORDER BY r.checked_at DESC LIMIT 1) AS last_status,
          (SELECT note FROM rank_history r WHERE r.keyword_id=k.id
           ORDER BY r.checked_at DESC LIMIT 1) AS last_note,
          (SELECT source FROM rank_history r WHERE r.keyword_id=k.id
           ORDER BY r.checked_at DESC LIMIT 1) AS last_source
        FROM keywords k WHERE k.site_id=? ORDER BY k.created_at
        """, (site_id,)).fetchall()
    return [row_to_dict(r) for r in rows]


def get_keyword(conn, keyword_id):
    return row_to_dict(conn.execute("SELECT * FROM keywords WHERE id=?", (keyword_id,)).fetchone())


def delete_keyword(conn, keyword_id):
    conn.execute("DELETE FROM rank_history WHERE keyword_id=?", (keyword_id,))
    conn.execute("DELETE FROM keywords WHERE id=?", (keyword_id,))


def due_keywords(conn):
    rows = conn.execute(
        "SELECT * FROM keywords WHERE enabled=1 AND (next_run_at IS NULL OR next_run_at<=?) ORDER BY next_run_at LIMIT 50",
        (now_iso(),)).fetchall()
    return [row_to_dict(r) for r in rows]


def bump_keyword_next_run(conn, keyword_id, interval_hours):
    from datetime import timedelta
    nxt = (datetime.now().astimezone() + timedelta(hours=max(1, int(interval_hours or 24)))).isoformat(timespec="seconds")
    conn.execute("UPDATE keywords SET next_run_at=?, updated_at=? WHERE id=?", (nxt, now_iso(), keyword_id))


def record_rank(conn, *, keyword_row, position, found_url="", source="", status="ok", note=""):
    rid = new_id("rank")
    conn.execute(
        """
        INSERT INTO rank_history(id, keyword_id, site_id, keyword, engine, position, found_url,
          source, status, note, checked_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (rid, keyword_row["id"], keyword_row["site_id"], keyword_row["keyword"],
         keyword_row["engine"], position, found_url or "", source, status, (note or "")[:500], now_iso()))
    return rid


def list_rank_history(conn, keyword_id, limit=60):
    rows = conn.execute(
        "SELECT * FROM rank_history WHERE keyword_id=? ORDER BY checked_at DESC LIMIT ?",
        (keyword_id, int(limit))).fetchall()
    return [row_to_dict(r) for r in rows]


def previous_rank(conn, keyword_id, exclude_id=None):
    if exclude_id:
        return row_to_dict(conn.execute(
            "SELECT * FROM rank_history WHERE keyword_id=? AND status='ok' AND position IS NOT NULL AND id!=? ORDER BY checked_at DESC LIMIT 1",
            (keyword_id, exclude_id)).fetchone())
    return row_to_dict(conn.execute(
        "SELECT * FROM rank_history WHERE keyword_id=? AND status='ok' AND position IS NOT NULL ORDER BY checked_at DESC LIMIT 1",
        (keyword_id,)).fetchone())


# ---- index history ----

def record_index_count(conn, *, site_id, engine, indexed_count, source="", status="ok", note=""):
    rid = new_id("idx")
    conn.execute(
        "INSERT INTO index_history(id, site_id, engine, indexed_count, source, status, note, checked_at) VALUES (?,?,?,?,?,?,?,?)",
        (rid, site_id, engine, indexed_count, source, status, (note or "")[:500], now_iso()))
    return rid


def list_index_history(conn, site_id, limit=60):
    rows = conn.execute(
        "SELECT * FROM index_history WHERE site_id=? ORDER BY checked_at DESC LIMIT ?",
        (site_id, int(limit))).fetchall()
    return [row_to_dict(r) for r in rows]


def previous_index_count(conn, site_id, engine, exclude_id=None):
    sql = ("SELECT * FROM index_history WHERE site_id=? AND engine=? AND status='ok' "
           "AND indexed_count IS NOT NULL")
    args: list = [site_id, engine]
    if exclude_id:
        sql += " AND id!=?"
        args.append(exclude_id)
    sql += " ORDER BY checked_at DESC LIMIT 1"
    return row_to_dict(conn.execute(sql, args).fetchone())


# ---- share links（只存 token 哈希） ----

def hash_share_token(token: str) -> str:
    import hashlib
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


def create_share_link(conn, *, task_id, created_by=None, days=7):
    """返回 (明文 token, 记录)。明文只在此刻返回一次，库里只存哈希。"""
    import secrets
    from datetime import timedelta
    token = secrets.token_urlsafe(32)
    days = max(1, min(365, int(days or 7)))
    expires = (datetime.now().astimezone() + timedelta(days=days)).isoformat(timespec="seconds")
    sid = new_id("share")
    conn.execute(
        "INSERT INTO share_links(id, task_id, token_hash, created_by, expires_at, created_at) VALUES (?,?,?,?,?,?)",
        (sid, task_id, hash_share_token(token), created_by, expires, now_iso()))
    row = row_to_dict(conn.execute("SELECT * FROM share_links WHERE id=?", (sid,)).fetchone())
    return token, row


def get_share_by_token(conn, token):
    if not token:
        return None
    return row_to_dict(conn.execute(
        "SELECT * FROM share_links WHERE token_hash=?", (hash_share_token(token),)).fetchone())


def share_link_state(share) -> str:
    """active / revoked / expired / missing"""
    if not share:
        return "missing"
    if share.get("revoked_at"):
        return "revoked"
    try:
        if datetime.fromisoformat(share["expires_at"]) < datetime.now().astimezone():
            return "expired"
    except (ValueError, KeyError, TypeError):
        return "expired"
    return "active"


def list_share_links(conn, task_id):
    rows = conn.execute(
        "SELECT * FROM share_links WHERE task_id=? ORDER BY created_at DESC", (task_id,)).fetchall()
    out = []
    for r in rows:
        d = row_to_dict(r)
        d["state"] = share_link_state(d)
        out.append(d)
    return out


def revoke_share_link(conn, share_id, task_id):
    cur = conn.execute(
        "UPDATE share_links SET revoked_at=? WHERE id=? AND task_id=? AND revoked_at IS NULL",
        (now_iso(), share_id, task_id))
    return cur.rowcount == 1


def touch_share_view(conn, share_id):
    conn.execute(
        "UPDATE share_links SET view_count=view_count+1, last_viewed_at=? WHERE id=?",
        (now_iso(), share_id))


# ---- link reports ----

def save_link_report(conn, *, site_id, url, host, data, created_by=None):
    rid = new_id("links")
    conn.execute(
        "INSERT INTO link_reports(id, site_id, url, host, data_json, created_by, created_at) VALUES (?,?,?,?,?,?,?)",
        (rid, site_id, url, host, dumps_json(data), created_by, now_iso()))
    return rid


def latest_link_report(conn, site_id=None, url=None):
    if site_id:
        row = conn.execute(
            "SELECT * FROM link_reports WHERE site_id=? ORDER BY created_at DESC LIMIT 1", (site_id,)).fetchone()
    elif url:
        row = conn.execute(
            "SELECT * FROM link_reports WHERE url=? ORDER BY created_at DESC LIMIT 1", (url,)).fetchone()
    else:
        return None
    d = row_to_dict(row)
    if d:
        d["data"] = loads_json(d.get("data_json"), {})
    return d
