from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .config import get_settings
from .db import (
    count_queued,
    create_task,
    find_active_task_for_host,
    get_site,
    get_task,
    init_db,
    list_sites,
    list_tasks,
    loads_json,
    queue_position,
    upsert_site,
    db_session,
)
from .safety import validate_public_http_url

settings = get_settings()
init_db(settings)

app = FastAPI(title="极光效能部SEO优化站", docs_url=None, redoc_url=None)
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
static_dir = Path(__file__).parent / "static"
static_dir.mkdir(exist_ok=True)
app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")


def enrich_task(conn, task: dict[str, Any]) -> dict[str, Any]:
    out = dict(task)
    out["queue_ahead"] = queue_position(conn, task["id"]) if task.get("status") == "queued" else 0
    out["scores"] = loads_json(task.get("scores_json"), {})
    out["findings"] = loads_json(task.get("findings_json"), [])
    out["meta"] = loads_json(task.get("meta_json"), {})
    out["compare"] = loads_json(task.get("compare_json"), None)
    return out


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    with db_session() as conn:
        sites = list_sites(conn)
    return templates.TemplateResponse(
        request,
        "home.html",
        {"title": "极光效能部SEO优化站", "sites": sites},
    )


@app.get("/sites", response_class=HTMLResponse)
def sites_page(request: Request):
    with db_session() as conn:
        sites = list_sites(conn)
    return templates.TemplateResponse(request, "sites.html", {"title": "站点列表", "sites": sites})


@app.post("/sites")
def sites_create(
    project_code: str = Form(""),
    name: str = Form(...),
    url: str = Form(...),
    environment: str = Form("正式"),
    monitor_enabled: Optional[str] = Form(None),
    monitor_interval_hours: int = Form(168),
):
    safety = validate_public_http_url(url)
    if not safety.ok:
        raise HTTPException(status_code=400, detail=safety.reason)
    with db_session() as conn:
        upsert_site(
            conn,
            project_code=project_code.strip(),
            name=name.strip() or safety.host,
            url=safety.normalized_url,
            environment=environment.strip() or "正式",
            monitor_enabled=bool(monitor_enabled),
            monitor_interval_hours=max(1, int(monitor_interval_hours or 168)),
        )
    return RedirectResponse("/sites", status_code=303)


@app.post("/sites/{site_id}/monitor")
def sites_monitor(
    site_id: str,
    monitor_enabled: Optional[str] = Form(None),
    monitor_interval_hours: int = Form(168),
    baseline_task_id: str = Form(""),
):
    with db_session() as conn:
        site = get_site(conn, site_id)
        if not site:
            raise HTTPException(404, "站点不存在")
        updated = upsert_site(
            conn,
            site_id=site_id,
            project_code=site["project_code"],
            name=site["name"],
            url=site["url"],
            environment=site["environment"],
            monitor_enabled=bool(monitor_enabled),
            monitor_interval_hours=max(1, int(monitor_interval_hours or 168)),
        )
        if baseline_task_id.strip():
            from .db import set_site_baseline, now_iso

            t = get_task(conn, baseline_task_id.strip())
            if not t or t.get("status") != "completed":
                raise HTTPException(400, "基线任务必须是已完成的任务")
            set_site_baseline(conn, site_id, baseline_task_id.strip())
        # 开启时立刻可调度
        if bool(monitor_enabled):
            from .db import now_iso

            conn.execute(
                "UPDATE sites SET next_run_at = ?, updated_at = ? WHERE id = ?",
                (now_iso(), now_iso(), site_id),
            )
    return RedirectResponse(f"/sites/{site_id}/monitor", status_code=303)


@app.get("/sites/{site_id}/monitor", response_class=HTMLResponse)
def monitor_page(request: Request, site_id: str):
    with db_session() as conn:
        site = get_site(conn, site_id)
        if not site:
            raise HTTPException(404, "站点不存在")
        tasks = [t for t in list_tasks(conn, 200) if t.get("site_id") == site_id and t.get("status") == "completed"]
    return templates.TemplateResponse(
        request,
        "monitor.html",
        {"title": "巡检设置", "site": site, "completed_tasks": tasks},
    )


@app.post("/audits")
def create_audit(
    url: str = Form(...),
    site_id: str = Form(""),
    project_code: str = Form(""),
):
    safety = validate_public_http_url(url)
    if not safety.ok:
        raise HTTPException(status_code=400, detail=safety.reason)

    with db_session() as conn:
        from .db import begin_immediate

        begin_immediate(conn)
        if count_queued(conn) >= settings.queue_limit:
            raise HTTPException(status_code=429, detail="队列已满，请稍后再试")

        sid = site_id.strip() or None
        if sid:
            site = get_site(conn, sid)
            if not site:
                raise HTTPException(404, "站点不存在")
        else:
            site = None

        active = find_active_task_for_host(conn, safety.host)
        if active:
            return RedirectResponse(f"/tasks/{active['id']}?dedup=1", status_code=303)

        task = create_task(
            conn,
            url=safety.normalized_url,
            normalized_host=safety.host,
            source="manual",
            site_id=sid,
        )
    return RedirectResponse(f"/tasks/{task['id']}", status_code=303)


@app.post("/sites/{site_id}/audit")
def audit_site(site_id: str):
    with db_session() as conn:
        site = get_site(conn, site_id)
        if not site:
            raise HTTPException(404, "站点不存在")
        url = site["url"]
    return create_audit(url=url, site_id=site_id)


@app.get("/tasks", response_class=HTMLResponse)
def history_page(request: Request):
    with db_session() as conn:
        tasks = list_tasks(conn, 200)
    return templates.TemplateResponse(request, "history.html", {"title": "历史", "tasks": tasks})


@app.get("/tasks/{task_id}", response_class=HTMLResponse)
def task_page(request: Request, task_id: str, dedup: Optional[str] = None):
    with db_session() as conn:
        task = get_task(conn, task_id)
        if not task:
            raise HTTPException(404, "任务不存在")
        task = enrich_task(conn, task)
    return templates.TemplateResponse(
        request,
        "task.html",
        {"title": "任务进度", "task": task, "dedup": bool(dedup)},
    )


@app.get("/api/tasks/{task_id}")
def task_api(task_id: str):
    with db_session() as conn:
        task = get_task(conn, task_id)
        if not task:
            raise HTTPException(404, "任务不存在")
        return enrich_task(conn, task)


@app.get("/tasks/{task_id}/result", response_class=HTMLResponse)
def result_page(request: Request, task_id: str):
    with db_session() as conn:
        task = get_task(conn, task_id)
        if not task:
            raise HTTPException(404, "任务不存在")
        task = enrich_task(conn, task)
    if task["status"] != "completed":
        return RedirectResponse(f"/tasks/{task_id}", status_code=303)
    return templates.TemplateResponse(request, "result.html", {"title": "审计结果", "task": task})


@app.get("/tasks/{task_id}/compare", response_class=HTMLResponse)
def compare_page(request: Request, task_id: str):
    with db_session() as conn:
        task = get_task(conn, task_id)
        if not task:
            raise HTTPException(404, "任务不存在")
        task = enrich_task(conn, task)
    if task.get("status") == "completed":
        from .auditor.compare import build_task_compare

        with db_session() as conn:
            baseline_task = _baseline_for(conn, task)
        task["compare"] = build_task_compare(settings, task, baseline_task) if baseline_task else None
        task["baseline_task_id"] = baseline_task["id"] if baseline_task else None
        task["is_baseline"] = bool(task.get("site_id")) and not baseline_task
    return templates.TemplateResponse(request, "compare.html", {"title": "对比结果", "task": task})


def _baseline_for(conn, task):
    """对比基准：站点指定的基线（须早于本任务且已完成），否则本任务之前最近一次成功结果。"""
    from .db import latest_completed_for_site

    if not task.get("site_id"):
        # 未登记站点：找同主机、早于本任务的最近成功任务
        row = conn.execute(
            """
            SELECT * FROM tasks WHERE normalized_host = ? AND status = 'completed'
              AND finished_at < ? AND id != ? ORDER BY finished_at DESC LIMIT 1
            """,
            (task["normalized_host"], task.get("finished_at") or "", task["id"]),
        ).fetchone()
        return dict(row) if row else None
    site = get_site(conn, task["site_id"])
    base = None
    if site and site.get("baseline_task_id") and site["baseline_task_id"] != task["id"]:
        b = get_task(conn, site["baseline_task_id"])
        if b and b.get("status") == "completed" and (b.get("finished_at") or "") <= (task.get("finished_at") or ""):
            base = b
    if base is None:
        row = conn.execute(
            """
            SELECT * FROM tasks WHERE site_id = ? AND status = 'completed'
              AND finished_at < ? AND id != ? ORDER BY finished_at DESC LIMIT 1
            """,
            (task["site_id"], task.get("finished_at") or "", task["id"]),
        ).fetchone()
        base = dict(row) if row else None
    return base


@app.get("/tasks/{task_id}/files/{name}")
def download_file(task_id: str, name: str):
    allowed = {
        "report.html": "report.html",
        "report.md": "report.md",
        "report.pdf": "report.pdf",
        "action-plan.md": "action-plan.md",
        "audit-data.json": "audit-data.json",
    }
    if name not in allowed:
        raise HTTPException(404, "文件不存在")
    path = settings.reports_dir / task_id / allowed[name]
    if not path.exists() or not path.is_file():
        raise HTTPException(404, "文件尚未生成")
    # 防止路径穿越：必须仍在 reports/task_id 下
    try:
        path.resolve().relative_to((settings.reports_dir / task_id).resolve())
    except ValueError:
        raise HTTPException(404, "文件不存在")
    media = {
        "report.html": "text/html; charset=utf-8",
        "report.md": "text/markdown; charset=utf-8",
        "report.pdf": "application/pdf",
        "action-plan.md": "text/markdown; charset=utf-8",
        "audit-data.json": "application/json",
    }
    return FileResponse(path, media_type=media.get(name), filename=f"{task_id}-{name}")


@app.get("/healthz")
def healthz():
    return {"ok": True, "service": "seo-site-web"}


@app.exception_handler(HTTPException)
async def http_exc_handler(request: Request, exc: HTTPException):
    accept = request.headers.get("accept", "")
    if "text/html" in accept and request.method in ("GET", "POST"):
        return templates.TemplateResponse(
            request,
            "error.html",
            {"title": "出错了", "detail": exc.detail, "status_code": exc.status_code},
            status_code=exc.status_code,
        )
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
