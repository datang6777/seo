from __future__ import annotations

import multiprocessing as mp
import signal
import time
import traceback
from urllib.parse import urlparse

from .auditor.compare import compare_scored, run_drift_compare
from .auditor.report import generate_reports
from .auditor.runner import AuditRunner
from .auditor.scoring import build_scored_result
from .config import get_settings
from .db import (
    bump_site_next_run,
    claim_next_task,
    complete_task,
    connect,
    count_queued,
    create_task,
    due_monitor_sites,
    fail_stale_running,
    fail_task,
    find_active_task_for_host,
    get_site,
    get_task,
    init_db,
    latest_completed_for_site,
    loads_json,
    set_site_baseline,
    touch_heartbeat,
)
from .safety import validate_public_http_url

RUNNING = True


def _stop(*_args):
    global RUNNING
    RUNNING = False


def process_task(task: dict, deadline_ts: float | None = None) -> None:
    settings = get_settings()
    task_id = task["id"]
    url = task["url"]
    work_dir = settings.raw_dir / task_id
    work_dir.mkdir(parents=True, exist_ok=True)

    def heartbeat(stage: str) -> None:
        with connect(settings) as conn:
            touch_heartbeat(conn, task_id, stage)

    try:
        with connect(settings) as conn:
            touch_heartbeat(conn, task_id, "fetch")

        runner = AuditRunner(settings, task_id, url, work_dir, deadline_ts=deadline_ts)
        raw = runner.run(heartbeat)

        if deadline_ts is not None and time.time() > deadline_ts:
            raise TimeoutError("单次审计超时")

        heartbeat("report")
        scored = build_scored_result(raw)

        compare = None
        site_id = task.get("site_id")
        if site_id:
            with connect(settings) as conn:
                site = get_site(conn, site_id)
                baseline_task = None
                if site and site.get("baseline_task_id"):
                    baseline_task = get_task(conn, site["baseline_task_id"])
                if baseline_task is None:
                    baseline_task = latest_completed_for_site(conn, site_id, before_task_id=task_id)
                if baseline_task and baseline_task.get("scores_json"):
                    raw_scores = loads_json(baseline_task.get("scores_json"), {})
                    if isinstance(raw_scores, list):
                        cats = raw_scores
                    elif isinstance(raw_scores, dict):
                        cats = raw_scores.get("categories") or []
                    else:
                        cats = []
                    baseline_scored = {
                        "health_score": baseline_task.get("health_score"),
                        "categories": cats,
                        "findings": loads_json(baseline_task.get("findings_json"), []),
                    }
                    compare = compare_scored(scored, baseline_scored)
                    host = urlparse(url).hostname or ""
                    drift = run_drift_compare(settings, url, host)
                    compare["page_drift"] = drift

        if deadline_ts is not None and time.time() > deadline_ts:
            raise TimeoutError("单次审计超时")

        heartbeat("report")
        paths = generate_reports(task_id=task_id, scored=scored, reports_dir=settings.reports_dir)
        scored.setdefault("meta", {})["report_paths"] = paths

        with connect(settings) as conn:
            complete_task(
                conn,
                task_id,
                health_score=int(scored["health_score"]),
                scores={"categories": scored["categories"], "top_findings": scored.get("top_findings"), "conclusion": scored.get("conclusion")},
                findings=scored.get("findings") or [],
                meta=scored.get("meta") or {},
                compare=compare,
            )
            if site_id:
                site = get_site(conn, site_id)
                if site and not site.get("baseline_task_id"):
                    set_site_baseline(conn, site_id, task_id)
    except TimeoutError:
        with connect(settings) as conn:
            fail_task(conn, task_id, "单次审计超时", stage="failed")
        raise
    except Exception as exc:  # noqa: BLE001
        err = f"{type(exc).__name__}: {exc}"
        traceback.print_exc()
        with connect(settings) as conn:
            fail_task(conn, task_id, err[:2000], stage="failed")


def _process_task_entry(task: dict, deadline_ts: float | None) -> None:
    """子进程入口。"""
    process_task(task, deadline_ts=deadline_ts)


def run_task_with_timeout(task: dict, timeout_sec: int) -> None:
    """超过上限时终止子进程，标记失败，再继续下一个。"""
    deadline = time.time() + timeout_sec
    ctx = mp.get_context("fork")
    proc = ctx.Process(target=_process_task_entry, args=(task, deadline))
    proc.start()
    proc.join(timeout_sec + 5)
    if proc.is_alive():
        proc.terminate()
        proc.join(10)
        if proc.is_alive():
            proc.kill()
            proc.join(5)
        settings = get_settings()
        with connect(settings) as conn:
            t = get_task(conn, task["id"])
            if t and t["status"] == "running":
                fail_task(conn, task["id"], "单次审计超时（已终止执行进程）", stage="failed")
        print(f"[worker] timeout killed {task['id']}", flush=True)
        return
    if proc.exitcode not in (0, None):
        # 子进程已自行 fail_task 或 complete
        print(f"[worker] child exit {proc.exitcode} for {task['id']}", flush=True)


def enqueue_due_monitors() -> None:
    settings = get_settings()
    with connect(settings) as conn:
        sites = due_monitor_sites(conn)
        for site in sites:
            safety = validate_public_http_url(site["url"], settings)
            if not safety.ok:
                bump_site_next_run(conn, site["id"], int(site["monitor_interval_hours"] or 168))
                continue
            host = safety.host
            active = find_active_task_for_host(conn, host)
            if active:
                bump_site_next_run(conn, site["id"], int(site["monitor_interval_hours"] or 168))
                continue
            if count_queued(conn) >= settings.queue_limit:
                break
            create_task(
                conn,
                url=safety.normalized_url or site["url"],
                normalized_host=host,
                source="scheduled",
                site_id=site["id"],
            )
            bump_site_next_run(conn, site["id"], int(site["monitor_interval_hours"] or 168))


def main() -> None:
    settings = get_settings()
    init_db(settings)
    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)
    print(f"[worker] started data={settings.data_dir}", flush=True)

    last_sched = 0.0
    while RUNNING:
        with connect(settings) as conn:
            fail_stale_running(conn, settings.heartbeat_timeout_sec)

        now = time.time()
        if now - last_sched >= settings.scheduler_tick_sec:
            try:
                enqueue_due_monitors()
            except Exception:
                traceback.print_exc()
            last_sched = now

        conn = connect(settings)
        try:
            task = claim_next_task(conn)
        finally:
            conn.close()

        if not task:
            time.sleep(2)
            continue

        print(f"[worker] claim {task['id']} {task['url']}", flush=True)
        run_task_with_timeout(task, settings.task_timeout_sec)
        print(f"[worker] done {task['id']}", flush=True)

    print("[worker] stopped", flush=True)


if __name__ == "__main__":
    main()
