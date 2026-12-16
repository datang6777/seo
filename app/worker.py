from __future__ import annotations

import multiprocessing as mp
import threading
import os
import signal
import sys
import time
import traceback
from urllib.parse import urlparse

from .auditor.compare import SCORING_VERSION, build_task_compare, run_drift_compare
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
    dumps_json,
    loads_json,
    set_site_baseline,
    touch_heartbeat,
    now_iso,
)
from .alerts import check_monitor_alert
from .auditor.compare import issue_key
from .db import list_finding_marks, site_key_for_task, update_mark_verify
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

    # 整个任务期间定期刷新心跳（抓取、检查、Lighthouse、报告、对比各阶段都覆盖），
    # 只有执行进程真的中断时心跳才会停。
    hb_stop = threading.Event()

    def _hb_loop() -> None:
        while not hb_stop.wait(15):
            try:
                with connect(settings) as conn:
                    conn.execute(
                        "UPDATE tasks SET heartbeat_at = ? WHERE id = ? AND status = 'running'",
                        (now_iso(), task_id),
                    )
            except Exception:
                pass

    hb_thread = threading.Thread(target=_hb_loop, daemon=True)
    hb_thread.start()

    try:
        with connect(settings) as conn:
            touch_heartbeat(conn, task_id, "fetch")

        runner = AuditRunner(
            settings, task_id, url, work_dir, deadline_ts=deadline_ts,
            mode=task.get("mode") or "full",
        )
        raw = runner.run(heartbeat)

        if deadline_ts is not None and time.time() > deadline_ts:
            raise TimeoutError("单次审计超时")

        heartbeat("scoring")
        scored = build_scored_result(raw)

        compare = None
        site_id = task.get("site_id")
        if site_id:
            with connect(settings) as conn:
                site = get_site(conn, site_id)
                baseline_task = None
                if site and site.get("baseline_task_id"):
                    baseline_task = get_task(conn, site["baseline_task_id"])
                    if baseline_task and (baseline_task["id"] == task_id or baseline_task.get("status") != "completed"):
                        baseline_task = None
                if baseline_task is None:
                    baseline_task = latest_completed_for_site(conn, site_id, before_task_id=task_id)
                if baseline_task and baseline_task.get("scores_json"):
                    current_task = {
                        "id": task_id,
                        "status": "completed",
                        "health_score": scored.get("health_score"),
                        "scores_json": dumps_json({"categories": scored.get("categories")}),
                        "findings_json": dumps_json(scored.get("findings") or []),
                        "meta_json": dumps_json({"scoring_version": SCORING_VERSION}),
                    }
                    compare = build_task_compare(settings, current_task, baseline_task)
                    if compare is not None:
                        host = urlparse(url).hostname or ""
                        compare["page_drift"] = run_drift_compare(settings, url, host)

        heartbeat("report")
        paths = generate_reports(task_id=task_id, scored=scored, reports_dir=settings.reports_dir)

        previous_task = None
        site_row = None
        if site_id:
            with connect(settings) as conn:
                site_row = get_site(conn, site_id)
                previous_task = latest_completed_for_site(conn, site_id, before_task_id=task_id)
        scored.setdefault("meta", {})["report_paths"] = paths

        with connect(settings) as conn:
            complete_task(
                conn,
                task_id,
                health_score=int(scored["health_score"]),
                scores={"categories": scored["categories"], "top_findings": scored.get("top_findings"), "conclusion": scored.get("conclusion"), "ai_visibility": scored.get("ai_visibility")},
                findings=scored.get("findings") or [],
                meta={**(scored.get("meta") or {}), "scoring_version": SCORING_VERSION},
                compare=compare,
            )
            if site_id:
                site = get_site(conn, site_id)
                if site and not site.get("baseline_task_id"):
                    set_site_baseline(conn, site_id, task_id)
            # 问题闭环核对：已标记修复的问题在本次是否仍出现
            present_keys = {
                issue_key(f) for f in (scored.get("findings") or []) if f.get("severity") != "info"
            }
            update_mark_verify(conn, site_key_for_task(task), present_keys, task_id)

        # 定时巡检告警（分数下跌超阈值 / 新增高级别问题）
        if task.get("source") == "scheduled":
            try:
                check_monitor_alert(
                    settings,
                    site=site_row,
                    url=url,
                    current_score=int(scored["health_score"]),
                    current_findings=scored.get("findings") or [],
                    previous_task=previous_task,
                )
            except Exception:
                traceback.print_exc()
    except TimeoutError:
        with connect(settings) as conn:
            fail_task(conn, task_id, "单次审计超时", stage="failed")
        raise
    except Exception as exc:  # noqa: BLE001
        err = f"{type(exc).__name__}: {exc}"
        traceback.print_exc()
        with connect(settings) as conn:
            fail_task(conn, task_id, err[:2000], stage="failed")
    finally:
        hb_stop.set()


def _process_task_entry(task: dict, deadline_ts: float | None) -> None:
    """子进程入口。"""
    process_task(task, deadline_ts=deadline_ts)


def run_task_with_timeout(task: dict, timeout_sec: int) -> None:
    """超过上限时终止子进程，标记失败，再继续下一个。"""
    deadline = time.time() + timeout_sec
    ctx = mp.get_context("spawn")  # 并发线程中 fork 易死锁，spawn 干净启动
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
        from .db import begin_immediate

        begin_immediate(conn)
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
                mode="full",
            )
            bump_site_next_run(conn, site["id"], int(site["monitor_interval_hours"] or 168))


_LOCK_FH = None


def acquire_single_instance_lock(settings) -> bool:
    """同一数据目录只允许一个执行进程。拿不到锁说明已有执行进程在跑。"""
    global _LOCK_FH
    import fcntl

    lock_path = settings.data_dir / "worker.lock"
    fh = open(lock_path, "a+")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return False
    fh.seek(0)
    fh.truncate()
    fh.write(str(os.getpid()))
    fh.flush()
    _LOCK_FH = fh
    return True


def main() -> None:
    settings = get_settings()
    if not acquire_single_instance_lock(settings):
        print("[worker] 已有执行进程在运行（worker.lock 被占用），本次不启动", flush=True)
        sys.exit(3)
    init_db(settings)
    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)
    print(f"[worker] started data={settings.data_dir}", flush=True)

    concurrency = max(1, int(settings.worker_concurrency or 1))
    print(f"[worker] concurrency={concurrency}", flush=True)
    active: list[threading.Thread] = []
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
            # 关键词排名 / 收录监控到期检查（独立线程，不阻塞任务领取）
            def _tracking():
                try:
                    from .tracking import run_due_tracking
                    run_due_tracking(settings)
                except Exception:
                    traceback.print_exc()
            threading.Thread(target=_tracking, daemon=True).start()
            last_sched = now

        active = [t for t in active if t.is_alive()]
        if len(active) >= concurrency:
            time.sleep(1)
            continue

        conn = connect(settings)
        try:
            task = claim_next_task(conn, max_running=concurrency)
        finally:
            conn.close()

        if not task:
            time.sleep(2)
            continue

        print(f"[worker] claim {task['id']} {task['url']} mode={task.get('mode') or 'full'}", flush=True)

        def _run(t=task):
            run_task_with_timeout(t, settings.task_timeout_sec)
            print(f"[worker] done {t['id']}", flush=True)

        th = threading.Thread(target=_run, daemon=True)
        th.start()
        active.append(th)

    for th in active:
        th.join(timeout=10)
    print("[worker] stopped", flush=True)


if __name__ == "__main__":
    main()
