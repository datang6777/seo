from __future__ import annotations

import html
import json
import shutil
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

import markdown

SEVERITY_CN = {
    "critical": "严重",
    "high": "高",
    "medium": "中",
    "low": "低",
    "info": "提示",
}


def _esc(text: Any) -> str:
    return html.escape("" if text is None else str(text), quote=True)


def build_markdown_report(task_id: str, scored: dict[str, Any], generated_at: str) -> str:
    meta = scored.get("meta") or {}
    url = meta.get("url") or ""
    health = scored.get("health_score")
    lines = [
        "# SEO 审计报告",
        "",
        f"- 任务编号：{task_id}",
        f"- 审计对象：**{url}**",
        f"- 生成时间：{generated_at}（Asia/Shanghai）",
        "- 检查方式：claude-seo 脚本只读审计；写报告 key 未配置时使用模板文字",
        "",
        "---",
        "",
        "## 1. 结论",
        "",
        f"**SEO 健康分：{health} / 100**（7 类加权）。",
        "",
    ]
    tops = scored.get("top_findings") or []
    if tops:
        lines.append("主要发现：")
        for i, t in enumerate(tops, 1):
            lines.append(f"{i}. {t}")
        lines.append("")

    lines.extend(["## 2. 覆盖范围与数据限制", ""])
    lines.append("| 项目 | 结果 |")
    lines.append("|---|---|")
    lines.append(f"| 爬取页数 | {meta.get('pages_crawled', '—')} |")
    probe = meta.get("sitemap_probe") or {}
    lines.append(
        f"| 站点 URL 探测 | 列出 {probe.get('urls_listed', '—')}，检查 {probe.get('checked', '—')}，noindex {probe.get('x_robots_noindex', '—')} |"
    )
    lh = meta.get("lighthouse") or {}
    if lh:
        lines.append(
            f"| Lighthouse 移动端 | 性能分 {lh.get('performance_score')}, LCP {lh.get('lcp')}, CLS {lh.get('cls')} |"
        )
    for lim in scored.get("limitations") or []:
        lines.append(f"| 限制 | {lim} |")
    lines.append("")

    lines.extend(["## 3. 加权得分", "", "| 类别 | 得分 | 权重 |", "|---|---|---|"])
    for cat in scored.get("categories") or []:
        lines.append(f"| {cat['name']} | {cat['score']} | {cat['weight']} |")
    lines.append("")

    lines.extend(["## 4. 发现列表", ""])
    for cat in scored.get("categories") or []:
        findings = cat.get("findings") or []
        if not findings:
            continue
        lines.append(f"### {cat['name']}（{cat['score']}）")
        lines.append("")
        for f in findings:
            sev = SEVERITY_CN.get(f.get("severity"), f.get("severity"))
            lines.append(f"- **[{sev}] {f.get('title')}**")
            if f.get("evidence"):
                lines.append(f"  - 证据：{f.get('evidence')}")
            if f.get("recommendation"):
                lines.append(f"  - 建议：{f.get('recommendation')}")
        lines.append("")

    lines.extend(
        [
            "## 5. 说明",
            "",
            "本报告由极光效能部 SEO 优化站模板生成。分数按发现严重程度启发式扣分，与人工判断分可能不同。",
            "检查只读，不登录目标站，不提交表单，不提交 IndexNow。",
            "",
        ]
    )
    return "\n".join(lines)


def build_action_plan(task_id: str, scored: dict[str, Any], generated_at: str) -> str:
    meta = scored.get("meta") or {}
    findings = [f for f in (scored.get("findings") or []) if f.get("severity") in ("critical", "high", "medium")]
    lines = [
        "# SEO 行动计划",
        "",
        f"- 任务编号：{task_id}",
        f"- 审计对象：{meta.get('url')}",
        f"- 生成时间：{generated_at}（Asia/Shanghai）",
        f"- 当前健康分：{scored.get('health_score')}",
        "",
        "## 立即处理（1–2 周）",
        "",
        "| # | 任务 | 优先级 | 建议 |",
        "|---|---|---|---|",
    ]
    n = 0
    for f in findings:
        if f.get("severity") not in ("critical", "high"):
            continue
        n += 1
        pri = "严重" if f.get("severity") == "critical" else "高"
        lines.append(f"| {n} | {f.get('title')} | {pri} | {f.get('recommendation')} |")
    if n == 0:
        lines.append("| 1 | 暂无严重/高优先级项 | — | 保持巡检 |")

    lines.extend(["", "## 策略性投入（2–8 周）", "", "| # | 任务 | 优先级 | 建议 |", "|---|---|---|---|"])
    m = 0
    for f in findings:
        if f.get("severity") != "medium":
            continue
        m += 1
        lines.append(f"| {m} | {f.get('title')} | 中 | {f.get('recommendation')} |")
    if m == 0:
        lines.append("| 1 | 持续优化内容与结构化数据 | 中 | 按巡检对比结果迭代 |")

    lines.extend(
        [
            "",
            "## 复查",
            "",
            "- 修复后在本站对同一网址再跑一次手动审计，并在对比页查看分数与问题变化。",
            "- 需要持续观察的站点，打开定时巡检。",
            "",
        ]
    )
    return "\n".join(lines)


def markdown_to_html_document(title: str, md_text: str) -> str:
    body = markdown.markdown(md_text, extensions=["tables", "fenced_code"])
    return (
        "<!DOCTYPE html>\n<html lang=\"zh-CN\">\n<head>\n<meta charset=\"utf-8\"/>\n"
        f"<title>{_esc(title)}</title>\n"
        "<style>\n"
        "body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; max-width: 920px; margin: 24px auto; padding: 0 16px; color: #1f2937; line-height: 1.6; }\n"
        "table { border-collapse: collapse; width: 100%; margin: 12px 0; }\n"
        "th, td { border: 1px solid #d1d5db; padding: 8px 10px; text-align: left; vertical-align: top; }\n"
        "th { background: #f3f4f6; }\n"
        "code { background: #f3f4f6; padding: 1px 4px; border-radius: 4px; }\n"
        "h1,h2,h3 { color: #111827; }\n"
        "</style>\n</head>\n<body>\n"
        f"{body}\n</body>\n</html>\n"
    )


def write_pdf_from_html(html_text: str, dest: Path) -> None:
    from weasyprint import HTML

    HTML(string=html_text, base_url=str(dest.parent)).write_pdf(str(dest))


def generate_reports(*, task_id: str, scored: dict[str, Any], reports_dir: Path) -> dict[str, str]:
    reports_dir.mkdir(parents=True, exist_ok=True)
    final_dir = reports_dir / task_id
    generated_at = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")

    md_report = build_markdown_report(task_id, scored, generated_at)
    md_action = build_action_plan(task_id, scored, generated_at)
    html_report = markdown_to_html_document(f"SEO审计报告 {task_id}", md_report)

    with tempfile.TemporaryDirectory(prefix=f"{task_id}_") as tmp:
        tmp_path = Path(tmp)
        (tmp_path / "report.md").write_text(md_report, encoding="utf-8")
        (tmp_path / "action-plan.md").write_text(md_action, encoding="utf-8")
        (tmp_path / "report.html").write_text(html_report, encoding="utf-8")
        (tmp_path / "audit-data.json").write_text(
            json.dumps(scored, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        try:
            write_pdf_from_html(html_report, tmp_path / "report.pdf")
        except Exception as exc:  # noqa: BLE001
            (tmp_path / "pdf-error.txt").write_text(str(exc), encoding="utf-8")

        if final_dir.exists():
            shutil.rmtree(final_dir)
        shutil.copytree(tmp_path, final_dir)

    paths = {
        "report_md": str(final_dir / "report.md"),
        "report_html": str(final_dir / "report.html"),
        "action_md": str(final_dir / "action-plan.md"),
        "audit_data": str(final_dir / "audit-data.json"),
    }
    if (final_dir / "report.pdf").exists():
        paths["report_pdf"] = str(final_dir / "report.pdf")
    return paths
