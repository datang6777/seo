from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .config import get_settings
from .db import (
    clear_login_failures,
    count_queued,
    find_recent_completed,
    list_finding_marks,
    login_failure_count,
    record_login_failure,
    site_key_for_task,
    upsert_finding_mark,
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


# ---------- 仅用于页面展示的格式化（不改变数据与业务逻辑） ----------
def fmt_time(value):
    """2026-12-16T13:40:22+08:00 -> 2026-12-16 13:40:22"""
    if not value:
        return "—"
    s = str(value).replace("T", " ")
    if len(s) > 19 and s[19] in "+-Z":
        s = s[:19]
    return s[:19] if len(s) >= 19 else s


_LABELS = {
    "manual": "手动", "scheduled": "定时巡检", "site": "站点",
    "queued": "排队中", "running": "执行中", "completed": "已完成", "failed": "失败",
    "fetch": "抓取", "check": "检查", "lighthouse": "性能测试", "scoring": "评分", "report": "生成报告",
    "quick": "快速检查", "full": "全量审计",
    "pending": "待处理", "fixed": "已修复", "ignored": "忽略",
    "not_fixed": "未真修复", "confirmed_fixed": "已确认修复",
    "critical": "严重", "high": "高", "medium": "中", "low": "低", "info": "提示",
    "warn": "警告", "warning": "警告", "error": "错误",
    "Technical SEO": "技术 SEO", "Content Quality": "内容质量", "On-Page SEO": "页面 SEO",
    "Schema / Structured Data": "结构化数据", "Performance (CWV)": "性能（核心指标）",
    "AI Search Readiness": "AI 搜索就绪度", "Images": "图片",
}


def cn_label(value):
    if value is None or value == "":
        return "—"
    return _LABELS.get(str(value), str(value))


templates.env.filters["fmt_time"] = fmt_time
templates.env.filters["cn"] = cn_label

_TITLE_CN = {
    "first-image-lazy-loaded": "首页首图使用了延迟加载（lazy）",
    "wide-dom-node": "DOM 节点过宽或过多",
    "title-too-short": "页面标题过短",
    "title-too-long": "页面标题过长",
    "missing-title": "缺少页面标题",
    "missing-meta-description": "缺少 meta description（页面描述）",
    "missing-h1": "缺少 H1 主标题",
    "multiple-h1": "存在多个 H1 主标题",
    "missing-canonical": "缺少 canonical 规范链接",
    "missing-open-graph": "缺少 Open Graph 分享信息",
    "thin-content": "页面正文内容偏薄",
    "missing-alt": "图片缺少 alt 替代文字",
    "missing-lang": "页面未声明语言",
    "missing-viewport": "缺少移动端 viewport 设置",
}


def finding_title(value):
    """展示用：把英文检查项标识翻成中文，不改动存储的数据。"""
    if value is None:
        return ""
    s = str(value)
    return _TITLE_CN.get(s.strip(), s)


def recommendation_cn(value):
    s = "" if value is None else str(value).strip()
    if s == "按页面检查项修复":
        return "按该检查项的要求修复（检查工具未给出更具体的建议）"
    return s


def _fmt_num(x, digits=2):
    try:
        return f"{float(x):.{digits}f}".rstrip("0").rstrip(".")
    except Exception:
        return str(x)


def evidence_cn(value):
    """展示用：把检查结果里的字段式 / 英文证据整理成中文说明。
    返回 {"text": 中文说明, "raw": 原文或 None}；原文放在可展开区域，不丢失内容。"""
    import json as _json
    import re as _re

    raw = "" if value is None else str(value).strip()
    if not raw:
        return {"text": "—", "raw": None}
    text = None

    m = _re.search(r"headers\.hsts\.present\s*=\s*(\w+)", raw)
    if m:
        text = "未检测到 HSTS（Strict-Transport-Security）响应头" if m.group(1) == "False" else "已检测到 HSTS 响应头"

    if text is None:
        m = _re.search(r"host_final=(\S+?)；sibling_final=(\S+?)；same_final_url=(\w+)", raw)
        if m:
            same = m.group(3) == "True"
            text = f"主域最终地址为 {m.group(1)}，www 域最终地址为 {m.group(2)}，" + ("两者已统一" if same else "两者没有统一到同一个地址")

    if text is None and "transport_check" in raw:
        text = "根据访问检测的结果判断，建议人工确认 www 是否已 301 跳转到主域"

    if text is None:
        m = _re.search(r'loading="lazy" on (\S+)', raw)
        if m:
            text = f"首屏图片设置了延迟加载（loading=\"lazy\"）：{m.group(1)}"

    if text is None:
        m = _re.search(r"<(\w+)> has (\d+) direct children", raw)
        if m:
            text = f"<{m.group(1)}> 元素下有 {m.group(2)} 个直接子元素，单个节点的子元素过多"

    if text is None and "llms" in raw.lower() and "evidence=" in raw:
        m = _re.search(r"evidence=(\{.*\})", raw)
        st = full = None
        if m:
            try:
                d = _json.loads(m.group(1))
                st, full = d.get("status"), d.get("llms_full_status")
            except Exception:
                pass
        if st is not None:
            text = f"/llms.txt 返回 HTTP {st}" + (f"，/llms-full.txt 返回 HTTP {full}" if full is not None else "") + "，站点未提供可用的 llms.txt"
        else:
            text = "未检测到可用的 /llms.txt"

    if text is None and raw.startswith("agentic_check"):
        text = "站点未在 robots.txt 中声明 Content-Signal 偏好" if "未声明" in raw else raw.replace("agentic_check:", "AI 访问检查：").strip()

    if text is None:
        m = _re.match(r"numeric LCP=([\d.]+)", raw)
        if m:
            text = f"最大内容绘制（LCP）耗时约 {_fmt_num(float(m.group(1)) / 1000, 1)} 秒"

    if text is None and "numeric=" in raw:
        m = _re.search(r"numeric=([\d.]+)", raw)
        base = _re.sub(r"；?numeric=[\d.]+", "", raw).strip("； ")
        if m and "LCP" in base:
            text = base + f"（约 {_fmt_num(float(m.group(1)) / 1000, 1)} 秒）"
        else:
            text = base

    if text is None and _re.search(r"CLS=[\d.]{6,}", raw):
        text = _re.sub(r"CLS=([\d.]{6,})", lambda mm: "CLS=" + _fmt_num(mm.group(1), 3), raw)
        text = text.replace(",", "，")

    if text is None:
        m = _re.match(r"(\d+) characters: (.*)", raw, _re.S)
        if m:
            text = f"标题长度 {m.group(1)} 个字符：{m.group(2)}"

    if text is None and raw.startswith('no <meta name="description">'):
        text = "页面没有带内容的 meta description（页面描述）"
    if text is None and raw.startswith("no H1 element"):
        text = "页面没有带文字的 H1 主标题"
    if text is None and raw.startswith('<no <link') or (text is None and 'no <link rel="canonical">' in raw):
        text = "页面没有设置 canonical 规范链接"
    if text is None and raw.startswith("no og:title"):
        text = "页面没有 og:title 和 og:image 分享信息"
    if text is None:
        m = _re.match(r"(\d+) words of visible body text", raw)
        if m:
            text = f"页面可见正文约 {m.group(1)} 个词，内容偏少"

    if text is None and "crawl_site" in raw:
        text = raw.replace("基于 crawl_site 的", "根据站点爬取结果中的").replace("基于 crawl_site", "根据站点爬取结果").replace("crawl_site", "站点爬取结果").replace("images_missing_alt", "缺少 alt 的图片")

    if text is None and raw.startswith("content_quality"):
        m = _re.search(r"得分=(\d+)", raw)
        text = f"首页内容质量得分 {m.group(1) if m else '—'}（满分 100）"

    if text is None and "schema_types" in raw:
        text = raw.replace("页含 schema_types", "页包含结构化数据")

    if text is None and "=>" in raw and "noindex" in raw.lower():
        urls = _re.findall(r"https?://\S+?\s*=>", raw)
        vals = set(v.strip() for v in _re.findall(r"=>\s*([^；;]+)", raw))
        if urls:
            text = f"列出的 {len(urls)} 个示例地址，其响应头带有 noindex（如 {urls[0].rsplit('=>', 1)[0].strip()}）" + (f"，响应头值为 {'、'.join(sorted(vals))}" if vals else "") + "。完整地址清单见下方原文"

    if text is None:
        m = _re.match(r"薄页平均词数约\s*([\d.]+)。示例：(\S+?)；", raw)
        if m:
            text = f"正文偏薄的页面平均约 {m.group(1)} 个词，示例页面：{m.group(2).rstrip('；')}。更多示例见下方原文"

    if text is None and "CLS=" in raw and _re.search(r"CLS=[\d.]{6,}", raw):
        text = _re.sub(r"CLS=([\d.]{6,})", lambda mm: "CLS=" + _fmt_num(mm.group(1), 3), raw)

    if text is None and "=>" in raw:
        text = raw.replace(" => ", " → 响应头：")

    if text is None:
        return {"text": raw, "raw": None}
    return {"text": text, "raw": raw if text != raw else None}


templates.env.filters["finding_title"] = finding_title
templates.env.filters["recommendation_cn"] = recommendation_cn
templates.env.filters["evidence_cn"] = evidence_cn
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


def attach_finding_marks(conn, task: dict[str, Any]) -> dict[str, Any]:
    """给问题清单附加稳定 issue_key、闭环标记状态，并算出已确认修复列表。"""
    from .auditor.compare import issue_key

    marks = {m["issue_key"]: m for m in list_finding_marks(conn, site_key_for_task(task))}
    present = set()
    for f in task.get("findings") or []:
        key = issue_key(f)
        f["issue_key"] = key
        present.add(key)
        mark = marks.get(key)
        f["mark_status"] = mark["status"] if mark else "pending"
        f["verify_status"] = mark.get("verify_status") or "" if mark else ""
    task["confirmed_fixed"] = [
        m for k, m in marks.items()
        if m.get("status") == "fixed" and k not in present
    ]
    return task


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


def build_dashboard(conn, user):
    """首页统计：仅基于当前用户可见数据，不编造。"""
    from collections import Counter
    from datetime import datetime, timedelta, timezone

    tasks = visible_tasks_for(conn, user, 2000) if user else []
    owned_sites = []
    if user:
        owned_sites = [dict(r) for r in conn.execute(
            "SELECT * FROM sites WHERE owner_user_id = ?", (user["id"],)
        ).fetchall()]

    queued = sum(1 for t in tasks if t.get("status") == "queued")
    running = sum(1 for t in tasks if t.get("status") == "running")
    completed = [t for t in tasks if t.get("status") == "completed"]
    failed = sum(1 for t in tasks if t.get("status") == "failed")
    scores = [t["health_score"] for t in completed if t.get("health_score") is not None]
    avg_score = round(sum(scores) / len(scores), 1) if scores else None

    # 近 14 天完成趋势（按本地日期）
    days = []
    today = datetime.now().astimezone().date()
    for i in range(13, -1, -1):
        days.append(today - timedelta(days=i))
    day_keys = [d.isoformat() for d in days]
    counts = Counter()
    for t in completed:
        fin = t.get("finished_at") or t.get("created_at") or ""
        try:
            # 取日期部分
            day = fin[:10]
            if day in counts or day in day_keys:
                counts[day] += 1
        except Exception:
            pass
    trend_labels = [d.strftime("%m-%d") for d in days]
    trend_values = [counts.get(k, 0) for k in day_keys]

    stats = {
        "total": len(tasks),
        "queued": queued,
        "running": running,
        "in_progress": queued + running,
        "completed": len(completed),
        "failed": failed,
        "avg_score": avg_score,
        "sites": len(owned_sites),
    }
    recent = tasks[:8]
    return stats, recent, trend_labels, trend_values




@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    user = current_user(request)
    with db_session() as conn:
        sites = _sites_for_view(conn, user)
        if user:
            stats, recent, trend_labels, trend_values = build_dashboard(conn, user)
        else:
            stats, recent, trend_labels, trend_values = {
                "total": 0, "queued": 0, "running": 0, "in_progress": 0,
                "completed": 0, "failed": 0, "avg_score": None, "sites": 0,
            }, [], [], []
    return templates.TemplateResponse(
        request,
        "home.html",
        {
            "title": "首页概览",
            "nav": "home",
            "sites": sites,
            "stats": stats,
            "recent": recent,
            "trend_labels": trend_labels,
            "trend_values": trend_values,
        },
    )


@app.get("/check", response_class=HTMLResponse)
def check_page(request: Request):
    user = current_user(request)
    with db_session() as conn:
        sites = _sites_for_view(conn, user) if user else []
        # 只展示当前用户自己的站点作归属选项
        if user:
            sites = [s for s in sites if s.get("owner_user_id") == user["id"]]
    return templates.TemplateResponse(
        request,
        "check.html",
        {"title": "开始检查", "nav": "check", "sites": sites},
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
    return templates.TemplateResponse(request, "sites.html", {"title": "站点", "nav": "sites", "sites": sites})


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
        {"title": "巡检设置", "nav": "sites", "site": site, "completed_tasks": tasks},
    )


@app.post("/audits")
def create_audit(
    request: Request,
    url: str = Form(...),
    site_id: str = Form(""),
    project_code: str = Form(""),
    mode: str = Form("full"),
    force_refresh: Optional[str] = Form(None),
):
    mode = mode if mode in ("quick", "full") else "full"
    safety = validate_public_http_url(url)
    if not safety.ok:
        with db_session() as conn:
            user = require_user(request)
            sites = [s for s in _sites_for_view(conn, user) if s.get("owner_user_id") == user["id"]]
        return templates.TemplateResponse(
            request,
            "check.html",
            {
                "title": "开始检查",
                "nav": "check",
                "sites": sites,
                "error": f"网址无法提交：{safety.reason}",
                "form_url": url,
                "form_site_id": site_id.strip(),
            },
            status_code=400,
        )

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

        # 结果缓存：时间窗内同网址+同模式的完成结果直接复用（可强制刷新绕过）
        if not force_refresh:
            cached = find_recent_completed(
                conn, safety.normalized_url, mode, settings.result_cache_hours
            )
            if cached and can_view_task(user, cached, _site_of(conn, cached)):
                return RedirectResponse(f"/tasks/{cached['id']}?cached=1", status_code=303)

        active = find_active_task_for_host(conn, safety.host, mode)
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
            mode=mode,
        )
    return RedirectResponse(f"/tasks/{task['id']}", status_code=303)


@app.post("/sites/{site_id}/audit")
def audit_site(request: Request, site_id: str):
    with db_session() as conn:
        site = get_site(conn, site_id)
        if not site:
            raise HTTPException(404, "站点不存在")
        url = site["url"]
    return create_audit(request=request, url=url, site_id=site_id, mode="full")


@app.get("/tasks", response_class=HTMLResponse)
def history_page(request: Request, status: str = "", q: str = "", page: int = 1):
    user = require_user(request)
    status_filter = (status or "").strip()
    q = (q or "").strip().lower()
    page = max(1, int(page or 1))
    per_page = 20
    with db_session() as conn:
        tasks = visible_tasks_for(conn, user, 2000)
    if status_filter:
        tasks = [t for t in tasks if t.get("status") == status_filter]
    if q:
        tasks = [t for t in tasks if q in (t.get("url") or "").lower() or q in (t.get("site_name") or "").lower()]
    total = len(tasks)
    pages = max(1, (total + per_page - 1) // per_page)
    if page > pages:
        page = pages
    start = (page - 1) * per_page
    page_tasks = tasks[start:start + per_page]
    return templates.TemplateResponse(
        request,
        "history.html",
        {
            "title": "历史",
            "nav": "history",
            "tasks": page_tasks,
            "status_filter": status_filter,
            "q": q,
            "page": page,
            "pages": pages,
            "total": total,
        },
    )


@app.get("/tasks/{task_id}", response_class=HTMLResponse)
def task_page(request: Request, task_id: str, dedup: Optional[str] = None, cached: Optional[str] = None):
    with db_session() as conn:
        _, task = load_visible_task(conn, request, task_id)
        task = enrich_task(conn, task)
    return templates.TemplateResponse(
        request,
        "task.html",
        {"title": "任务详情", "nav": "history", "task": task, "dedup": bool(dedup), "cached": bool(cached)},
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
        task = attach_finding_marks(conn, enrich_task(conn, task))
    if task["status"] != "completed":
        return RedirectResponse(f"/tasks/{task_id}", status_code=303)
    return templates.TemplateResponse(request, "result.html", {"title": "审计结果", "nav": "history", "task": task})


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
    return templates.TemplateResponse(request, "compare.html", {"title": "对比结果", "nav": "history", "task": task})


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


@app.get("/api/tasks/{task_id}/events")
async def task_events(request: Request, task_id: str):
    """SSE 推送任务阶段进度；终态后关闭。前端保留轮询兜底。"""
    with db_session() as conn:
        load_visible_task(conn, request, task_id)

    async def gen():
        last = None
        for _ in range(3600):
            if await request.is_disconnected():
                break
            with db_session() as conn:
                task = get_task(conn, task_id)
                if not task:
                    yield "event: error\ndata: {\"detail\": \"任务不存在\"}\n\n"
                    break
                payload = {
                    "id": task["id"],
                    "status": task["status"],
                    "stage": task.get("stage"),
                    "queue_ahead": queue_position(conn, task_id) if task["status"] == "queued" else 0,
                    "health_score": task.get("health_score"),
                    "error_message": task.get("error_message"),
                    "heartbeat_at": task.get("heartbeat_at"),
                }
            text = json.dumps(payload, ensure_ascii=False)
            if text != last:
                yield f"event: progress\ndata: {text}\n\n"
                last = text
            else:
                yield ": keepalive\n\n"
            if payload["status"] in ("completed", "failed"):
                break
            await asyncio.sleep(1)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/tasks/{task_id}/findings/mark")
def mark_finding(
    request: Request,
    task_id: str,
    issue_key: str = Form(...),
    title: str = Form(""),
    category: str = Form(""),
    status: str = Form("pending"),
):
    with db_session() as conn:
        user, task = load_visible_task(conn, request, task_id)
        upsert_finding_mark(
            conn,
            site_key=site_key_for_task(task),
            issue_key=issue_key.strip(),
            title=title.strip(),
            category=category.strip(),
            status=status.strip(),
            marked_by=user["id"],
            last_task_id=task_id,
        )
    return RedirectResponse(f"/tasks/{task_id}/result#issues", status_code=303)


@app.get("/versus", response_class=HTMLResponse)
def versus_page(request: Request, a: str = "", b: str = ""):
    """竞品对比：选两个已完成任务并排对比。"""
    user = require_user(request)
    with db_session() as conn:
        completed = [
            t for t in visible_tasks_for(conn, user, 1000) if t.get("status") == "completed"
        ]
        task_a = task_b = None
        comparison = None
        if a and b and a != b:
            _, raw_a = load_visible_task(conn, request, a)
            _, raw_b = load_visible_task(conn, request, b)
            if raw_a.get("status") == "completed" and raw_b.get("status") == "completed":
                task_a = enrich_task(conn, raw_a)
                task_b = enrich_task(conn, raw_b)
                from .auditor.compare import compare_scored

                def scored_of(t):
                    return {
                        "health_score": t.get("health_score"),
                        "categories": (t.get("scores") or {}).get("categories") or [],
                        "findings": t.get("findings") or [],
                    }

                comparison = compare_scored(scored_of(task_a), scored_of(task_b))
    return templates.TemplateResponse(
        request,
        "versus.html",
        {
            "title": "竞品对比",
            "nav": "versus",
            "completed": completed,
            "task_a": task_a,
            "task_b": task_b,
            "comparison": comparison,
            "sel_a": a,
            "sel_b": b,
        },
    )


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
    return templates.TemplateResponse(
        request, "register.html",
        {"title": "注册", "error": None, "need_invite": bool(settings.register_invite_code)},
    )


@app.post("/register")
def register(request: Request, username: str = Form(...), password: str = Form(...), password2: str = Form(...), invite_code: str = Form("")):
    username = username.strip()
    error = None
    if settings.register_invite_code:
        import hmac as _hmac

        if not _hmac.compare_digest(invite_code.strip(), settings.register_invite_code):
            error = "邀请码不正确，请向管理员索取邀请码后再注册"
    if not USERNAME_RE.match(username):
        error = "用户名需为 2–32 位字母、数字、下划线、中划线或中文"
    elif len(password) < 8:
        error = "密码至少 8 位"
    elif password != password2:
        error = "两次输入的密码不一致"
    if error:
        return templates.TemplateResponse(request, "register.html", {"title": "注册", "error": error, "username": username, "need_invite": bool(settings.register_invite_code)}, status_code=400)
    with db_session() as conn:
        if conn.execute("SELECT 1 FROM users WHERE username = ?", (username,)).fetchone():
            return templates.TemplateResponse(request, "register.html", {"title": "注册", "error": "用户名已被使用，请换一个用户名，或直接去登录", "username": username, "need_invite": bool(settings.register_invite_code)}, status_code=400)
        uid = new_id("user")
        conn.execute(
            "INSERT INTO users(id, username, password_hash, is_internal, created_at) VALUES (?, ?, ?, 0, ?)",
            (uid, username, auth.hash_password(password), now_iso()),
        )
    token = auth.create_session(uid)
    return _set_session_cookie(RedirectResponse("/", status_code=303), token)


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/", logged_out: Optional[str] = None):
    if current_user(request) and not logged_out:
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(request, "login.html", {"title": "登录", "error": None, "next": next, "logged_out": bool(logged_out)})


@app.post("/login")
def login(request: Request, username: str = Form(...), password: str = Form(...), next: str = Form("/")):
    username = username.strip()
    ip = request.client.host if request.client else ""
    with db_session() as conn:
        failures = login_failure_count(conn, username, ip, settings.login_lock_minutes)
        row = conn.execute("SELECT id, password_hash FROM users WHERE username = ?", (username,)).fetchone()
    if failures >= max(1, settings.login_max_failures):
        return templates.TemplateResponse(
            request, "login.html",
            {"title": "登录", "error": f"登录失败次数过多，已暂时锁定，请 {settings.login_lock_minutes} 分钟后再试。", "next": next, "username": username},
            status_code=429,
        )
    if not row or not auth.verify_password(password, row["password_hash"]):
        with db_session() as conn:
            record_login_failure(conn, username, ip)
        return templates.TemplateResponse(
            request, "login.html", {"title": "登录", "error": "用户名或密码不正确，请检查后重试。没有账号可以先注册。", "next": next, "username": username}, status_code=401
        )
    with db_session() as conn:
        clear_login_failures(conn, username, ip)
    if not next.startswith("/") or next.startswith("//"):
        next = "/"
    token = auth.create_session(row["id"])
    return _set_session_cookie(RedirectResponse(next, status_code=303), token)


@app.post("/logout")
def logout(request: Request):
    auth.delete_session(request.cookies.get(SESSION_COOKIE))
    resp = RedirectResponse("/login?logged_out=1", status_code=303)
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
        {"title": "个人中心", "nav": "me", "tasks": mine, "scheduled": scheduled, "legacy": legacy, "owned_sites": owned_sites},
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
