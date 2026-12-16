from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import Response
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
from . import auth
from .auth import SESSION_COOKIE, can_view_task, current_user
from .db import begin_immediate, new_id, now_iso

settings = get_settings()
init_db(settings)

app = FastAPI(title="极光效能部SEO优化站", docs_url=None, redoc_url=None)
def _ctx_user(request: Request) -> dict[str, Any]:
    return {"user": current_user(request)}


templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"), context_processors=[_ctx_user])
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


def render(request: Request, name: str, ctx: dict[str, Any], status_code: int = 200):
    ctx = dict(ctx)
    ctx["user"] = current_user(request)
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)


def require_user(request: Request) -> dict[str, Any]:
    user = current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="请先登录后再查看或提交检测")
    return user


def _site_of(conn, task) -> Optional[dict[str, Any]]:
    return get_site(conn, task["site_id"]) if task.get("site_id") else None


def load_visible_task(conn, request: Request, task_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """登录且有权查看才返回任务；否则一律 404，不透露任务是否存在。"""
    user = require_user(request)
    task = get_task(conn, task_id)
    if not task or not can_view_task(user, task, _site_of(conn, task)):
        raise HTTPException(404, "任务不存在或无权查看")
    return user, task


def visible_tasks_for(conn, user: dict[str, Any], limit: int = 500) -> list[dict[str, Any]]:
    out = []
    for t in list_tasks(conn, limit):
        if can_view_task(user, t, _site_of(conn, t)):
            out.append(t)
    return out


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    user = current_user(request)
    with db_session() as conn:
        sites = _sites_for_view(conn, user)
    return templates.TemplateResponse(
        request,
        "home.html",
        {"title": "极光效能部SEO优化站", "sites": sites},
    )


def _sites_for_view(conn, user):
    """站点列表里的最近健康分，只在该次结果对当前用户可见时显示。"""
    sites = list_sites(conn)
    for s in sites:
        row = conn.execute(
            "SELECT * FROM tasks WHERE site_id = ? AND status = 'completed' ORDER BY finished_at DESC LIMIT 1",
            (s["id"],),
        ).fetchone()
        if not row or not can_view_task(user, dict(row), s):
            s["last_health_score"] = None
            s["last_finished_at"] = None
    return sites


@app.get("/sites", response_class=HTMLResponse)
def sites_page(request: Request):
    user = current_user(request)
    with db_session() as conn:
        sites = _sites_for_view(conn, user)
    return templates.TemplateResponse(request, "sites.html", {"title": "站点列表", "sites": sites})


@app.post("/sites")
def sites_create(
    request: Request,
    project_code: str = Form(""),
    name: str = Form(...),
    url: str = Form(...),
    environment: str = Form("正式"),
    monitor_enabled: Optional[str] = Form(None),
    monitor_interval_hours: int = Form(168),
):
    user = require_user(request)
    safety = validate_public_http_url(url)
    if not safety.ok:
        raise HTTPException(status_code=400, detail=safety.reason)
    with db_session() as conn:
        site = upsert_site(
            conn,
            project_code=project_code.strip(),
            name=name.strip() or safety.host,
            url=safety.normalized_url,
            environment=environment.strip() or "正式",
            monitor_enabled=bool(monitor_enabled),
            monitor_interval_hours=max(1, int(monitor_interval_hours or 168)),
        )
        conn.execute("UPDATE sites SET owner_user_id = ? WHERE id = ? AND owner_user_id IS NULL", (user["id"], site["id"]))
    return RedirectResponse("/sites", status_code=303)


@app.post("/sites/{site_id}/monitor")
def sites_monitor(
    request: Request,
    site_id: str,
    monitor_enabled: Optional[str] = Form(None),
    monitor_interval_hours: int = Form(168),
    baseline_task_id: str = Form(""),
):
    user = require_user(request)
    with db_session() as conn:
        site = get_site(conn, site_id)
        if not site:
            raise HTTPException(404, "站点不存在")
        if site.get("owner_user_id") and site["owner_user_id"] != user["id"] and not user.get("is_internal"):
            raise HTTPException(403, "只有站点登记人可以修改巡检设置")
        if not site.get("owner_user_id") and not user.get("is_internal"):
            raise HTTPException(403, "该站点没有登记人，只有内部账号可以修改巡检设置")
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
            if not can_view_task(user, t, site):
                raise HTTPException(403, "只能选择自己可见的任务作为基线")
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
    user = require_user(request)
    with db_session() as conn:
        site = get_site(conn, site_id)
        if not site:
            raise HTTPException(404, "站点不存在")
        # 只列出当前用户可见的已完成任务，避免暴露别人的任务编号和分数
        tasks = [
            t for t in list_tasks(conn, 500)
            if t.get("site_id") == site_id and t.get("status") == "completed" and can_view_task(user, t, site)
        ]
        if site.get("baseline_task_id") and site["baseline_task_id"] not in {t["id"] for t in tasks}:
            site = dict(site)
            site["baseline_task_id"] = None
    return templates.TemplateResponse(
        request,
        "monitor.html",
        {"title": "巡检设置", "site": site, "completed_tasks": tasks},
    )


@app.post("/audits")
def create_audit(
    request: Request,
    url: str = Form(...),
    site_id: str = Form(""),
    project_code: str = Form(""),
):
    safety = validate_public_http_url(url)
    if not safety.ok:
        raise HTTPException(status_code=400, detail=safety.reason)

    with db_session() as conn:
        user = require_user(request)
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
            if can_view_task(user, active, _site_of(conn, active)):
                return RedirectResponse(f"/tasks/{active['id']}?dedup=1", status_code=303)
            # 同一站点已有别人的未完成任务：不重复执行，也不暴露对方的任务编号和详情
            return templates.TemplateResponse(
                request,
                "dedup_other.html",
                {"title": "该站点正在检查中"},
                status_code=409,
            )

        task = create_task(
            conn,
            url=safety.normalized_url,
            normalized_host=safety.host,
            source="manual",
            site_id=sid,
            owner_user_id=user["id"],
        )
    return RedirectResponse(f"/tasks/{task['id']}", status_code=303)


@app.post("/sites/{site_id}/audit")
def audit_site(request: Request, site_id: str):
    with db_session() as conn:
        site = get_site(conn, site_id)
        if not site:
            raise HTTPException(404, "站点不存在")
        url = site["url"]
    return create_audit(request=request, url=url, site_id=site_id)


@app.get("/tasks", response_class=HTMLResponse)
def history_page(request: Request):
    user = require_user(request)
    with db_session() as conn:
        tasks = visible_tasks_for(conn, user, 500)
    return templates.TemplateResponse(request, "history.html", {"title": "历史", "tasks": tasks})


@app.get("/tasks/{task_id}", response_class=HTMLResponse)
def task_page(request: Request, task_id: str, dedup: Optional[str] = None):
    with db_session() as conn:
        _, task = load_visible_task(conn, request, task_id)
        task = enrich_task(conn, task)
    return templates.TemplateResponse(
        request,
        "task.html",
        {"title": "任务进度", "task": task, "dedup": bool(dedup)},
    )


@app.get("/api/tasks/{task_id}")
def task_api(request: Request, task_id: str):
    with db_session() as conn:
        _, task = load_visible_task(conn, request, task_id)
        return enrich_task(conn, task)


@app.get("/tasks/{task_id}/result", response_class=HTMLResponse)
def result_page(request: Request, task_id: str):
    with db_session() as conn:
        _, task = load_visible_task(conn, request, task_id)
        task = enrich_task(conn, task)
    if task["status"] != "completed":
        return RedirectResponse(f"/tasks/{task_id}", status_code=303)
    return templates.TemplateResponse(request, "result.html", {"title": "审计结果", "task": task})


@app.get("/tasks/{task_id}/compare", response_class=HTMLResponse)
def compare_page(request: Request, task_id: str):
    with db_session() as conn:
        user, task = load_visible_task(conn, request, task_id)
        task = enrich_task(conn, task)
    if task.get("status") == "completed":
        from .auditor.compare import build_task_compare

        with db_session() as conn:
            baseline_task = _baseline_for(conn, task, user)
        task["compare"] = build_task_compare(settings, task, baseline_task) if baseline_task else None
        task["baseline_task_id"] = baseline_task["id"] if baseline_task else None
        task["is_baseline"] = bool(task.get("site_id")) and not baseline_task
    return templates.TemplateResponse(request, "compare.html", {"title": "对比结果", "task": task})


def _baseline_for(conn, task, user=None):
    """对比基准：站点指定的基线（须早于本任务且已完成），否则本任务之前最近一次成功结果。
    只在当前用户有权查看的结果里选，避免通过对比页看到别人的报告。"""
    def visible(row) -> bool:
        if row is None:
            return False
        d = dict(row)
        return can_view_task(user, d, _site_of(conn, d))

    before = task.get("finished_at") or ""
    if not task.get("site_id"):
        rows = conn.execute(
            """
            SELECT * FROM tasks WHERE normalized_host = ? AND status = 'completed'
              AND finished_at < ? AND id != ? ORDER BY finished_at DESC
            """,
            (task["normalized_host"], before, task["id"]),
        ).fetchall()
        for row in rows:
            if visible(row):
                return dict(row)
        return None
    site = get_site(conn, task["site_id"])
    if site and site.get("baseline_task_id") and site["baseline_task_id"] != task["id"]:
        b = get_task(conn, site["baseline_task_id"])
        if b and b.get("status") == "completed" and (b.get("finished_at") or "") <= before and visible(b):
            return b
    rows = conn.execute(
        """
        SELECT * FROM tasks WHERE site_id = ? AND status = 'completed'
          AND finished_at < ? AND id != ? ORDER BY finished_at DESC
        """,
        (task["site_id"], before, task["id"]),
    ).fetchall()
    for row in rows:
        if visible(row):
            return dict(row)
    return None


@app.get("/tasks/{task_id}/files/{name}")
def download_file(request: Request, task_id: str, name: str):
    with db_session() as conn:
        load_visible_task(conn, request, task_id)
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


# ---------------- 注册 / 登录 / 个人中心 ----------------

import re as _re

USERNAME_RE = _re.compile(r"^[A-Za-z0-9_\u4e00-\u9fff-]{2,32}$")


def _set_session_cookie(resp, token: str):
    resp.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=auth.SESSION_DAYS * 86400,
        httponly=True,
        samesite="lax",
        path="/",
    )
    return resp


@app.get("/register", response_class=HTMLResponse)
def register_page(request: Request):
    return templates.TemplateResponse(request, "register.html", {"title": "注册", "error": None})


@app.post("/register")
def register(request: Request, username: str = Form(...), password: str = Form(...), password2: str = Form(...)):
    username = username.strip()
    error = None
    if not USERNAME_RE.match(username):
        error = "用户名需为 2–32 位字母、数字、下划线、中划线或中文"
    elif len(password) < 8:
        error = "密码至少 8 位"
    elif password != password2:
        error = "两次输入的密码不一致"
    if error:
        return templates.TemplateResponse(request, "register.html", {"title": "注册", "error": error}, status_code=400)
    with db_session() as conn:
        if conn.execute("SELECT 1 FROM users WHERE username = ?", (username,)).fetchone():
            return templates.TemplateResponse(request, "register.html", {"title": "注册", "error": "用户名已被使用"}, status_code=400)
        uid = new_id("user")
        conn.execute(
            "INSERT INTO users(id, username, password_hash, is_internal, created_at) VALUES (?, ?, ?, 0, ?)",
            (uid, username, auth.hash_password(password), now_iso()),
        )
    token = auth.create_session(uid)
    return _set_session_cookie(RedirectResponse("/me", status_code=303), token)


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/me"):
    return templates.TemplateResponse(request, "login.html", {"title": "登录", "error": None, "next": next})


@app.post("/login")
def login(request: Request, username: str = Form(...), password: str = Form(...), next: str = Form("/me")):
    with db_session() as conn:
        row = conn.execute("SELECT id, password_hash FROM users WHERE username = ?", (username.strip(),)).fetchone()
    if not row or not auth.verify_password(password, row["password_hash"]):
        return templates.TemplateResponse(
            request, "login.html", {"title": "登录", "error": "用户名或密码不正确", "next": next}, status_code=401
        )
    if not next.startswith("/") or next.startswith("//"):
        next = "/me"
    token = auth.create_session(row["id"])
    return _set_session_cookie(RedirectResponse(next, status_code=303), token)


@app.post("/logout")
def logout(request: Request):
    auth.delete_session(request.cookies.get(SESSION_COOKIE))
    resp = RedirectResponse("/", status_code=303)
    resp.delete_cookie(SESSION_COOKIE, path="/")
    return resp


@app.get("/me", response_class=HTMLResponse)
def me_page(request: Request):
    user = current_user(request)
    if not user:
        return RedirectResponse("/login?next=/me", status_code=303)
    with db_session() as conn:
        tasks = visible_tasks_for(conn, user, 500)
        owned_sites = [dict(r) for r in conn.execute("SELECT * FROM sites WHERE owner_user_id = ? ORDER BY updated_at DESC", (user["id"],)).fetchall()]
    mine = [t for t in tasks if t.get("owner_user_id") == user["id"]]
    scheduled = [t for t in tasks if t.get("source") == "scheduled" and t.get("owner_user_id") != user["id"]]
    legacy = [t for t in tasks if not t.get("owner_user_id") and t.get("source") != "scheduled"]
    return templates.TemplateResponse(
        request,
        "me.html",
        {"title": "个人中心", "tasks": mine, "scheduled": scheduled, "legacy": legacy, "owned_sites": owned_sites},
    )


@app.exception_handler(HTTPException)
async def http_exc_handler(request: Request, exc: HTTPException):
    accept = request.headers.get("accept", "")
    if exc.status_code == 401 and request.method == "GET" and not request.url.path.startswith("/api/"):
        return RedirectResponse("/login?next=" + request.url.path, status_code=303)
    if "text/html" in accept and request.method in ("GET", "POST"):
        return templates.TemplateResponse(
            request,
            "error.html",
            {"title": "出错了", "detail": exc.detail, "status_code": exc.status_code},
            status_code=exc.status_code,
        )
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
