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
SEVERITY_ORDER = ["critical", "high", "medium", "low", "info"]


def _esc(text: Any) -> str:
    return html.escape("" if text is None else str(text), quote=True)


def build_markdown_report(task_id: str, scored: dict[str, Any], generated_at: str) -> str:
    meta = scored.get("meta") or {}
    url = meta.get("url") or ""
    health = scored.get("health_score")
    tops = scored.get("top_findings") or []
    conclusion = scored.get("conclusion") or (tops[0] if tops else "见下列发现")

    lines: list[str] = [
        "# JG-SEO 审计报告",
        "",
        f"- 任务编号：{task_id}",
        f"- 审计对象：**{url}**",
        f"- 生成时间：{generated_at}（Asia/Shanghai）",
        "- 检查方式：claude-seo 脚本只读审计；写报告 key 未配置时使用模板文字（含证据、影响与建议）",
        "- 说明：分数按发现严重程度与类别上限启发式计算，与人工判断分可能不同，但应反映同类问题轻重",
        "",
        "---",
        "",
        "## 1. 结论（先看这里）",
        "",
        f"**SEO 健康分：{health} / 100**（7 类加权）。",
        "",
        f"**最大的问题：{conclusion}**",
        "",
    ]
    if tops:
        lines.append("前几大阻碍：")
        for i, t in enumerate(tops, 1):
            # 找到对应 severity
            sev = ""
            for f in scored.get("findings") or []:
                if f.get("title") == t:
                    sev = SEVERITY_CN.get(str(f.get("severity")), str(f.get("severity")))
                    break
            prefix = f"**{sev}**：" if sev else ""
            lines.append(f"{i}. {prefix}{t}")
        lines.append("")
    lines.append("最大的改进杠杆：优先处理「严重/高」级别中影响收录与主内容的问题，再处理性能与增强项。")
    lines.append("")

    lines.extend(["## 2. 覆盖范围与数据限制", "", "| 项目 | 结果 |", "|---|---|"])
    lines.append(f"| 爬取页数 | {meta.get('pages_crawled', '—')} |")
    probe = meta.get("sitemap_probe") or {}
    lines.append(
        f"| 站点 URL 探测 | 列出 {probe.get('urls_listed', '—')}，检查 {probe.get('checked', '—')}，响应头 noindex {probe.get('x_robots_noindex', '—')} |"
    )
    if probe.get("samples"):
        samp = probe["samples"][0]
        lines.append(f"| noindex 示例 | {samp.get('url')} → {samp.get('x_robots_tag')} |")
    lh = meta.get("lighthouse") or {}
    if lh:
        lines.append(
            f"| Lighthouse 移动端（实验室） | 性能分 {lh.get('performance_score')}，LCP {lh.get('lcp')}，CLS {lh.get('cls')}，TBT {lh.get('tbt')} |"
        )
    lines.append(f"| HSTS | present={meta.get('transport_hsts_present')} |")
    for lim in scored.get("limitations") or []:
        lines.append(f"| 限制 | {lim} |")
    lines.append("")

    lines.extend(
        [
            "## 3. 加权得分",
            "",
            "| 类别 | 得分 | 权重 |",
            "|---|---|---|",
        ]
    )
    for cat in scored.get("categories") or []:
        score_txt = "未检测" if cat.get("score") is None else str(cat["score"])
        lines.append(f"| {cat['name']} | {score_txt} | {cat['weight']} |")
    lines.append("")
    lines.append(f"健康分 = 已检测类别按权重加权平均后四舍五入（未检测类别不计入） = **{health}**。")
    lines.append("")

    lines.extend(["## 4. 发现列表（按严重程度）", ""])
    all_findings = [f for f in (scored.get("findings") or []) if f.get("severity") != "info"]
    all_findings.sort(key=lambda f: SEVERITY_ORDER.index(str(f.get("severity"))) if str(f.get("severity")) in SEVERITY_ORDER else 9)

    if not all_findings:
        lines.append("未发现非提示级问题。")
        lines.append("")
    else:
        for i, f in enumerate(all_findings, 1):
            sev = SEVERITY_CN.get(str(f.get("severity")), str(f.get("severity")))
            lines.append(f"### {i}. [{sev}] {f.get('title')}")
            lines.append("")
            lines.append(f"- **类别**：{f.get('category')}")
            if f.get("evidence"):
                lines.append(f"- **证据**：{f.get('evidence')}")
            if f.get("impact"):
                lines.append(f"- **影响**：{f.get('impact')}")
            if f.get("recommendation"):
                lines.append(f"- **建议**：{f.get('recommendation')}")
            lines.append("")

    # 按类别再汇总一份，方便对照 7 类
    lines.extend(["## 5. 按类别查看", ""])
    for cat in scored.get("categories") or []:
        findings = cat.get("findings") or []
        score_txt = "未检测" if cat.get("score") is None else str(cat["score"])
        lines.append(f"### {cat['name']}（{score_txt} / 权重 {cat['weight']}）")
        lines.append("")
        if not findings:
            lines.append("无非提示级发现。")
            lines.append("")
            continue
        for f in findings:
            sev = SEVERITY_CN.get(str(f.get("severity")), str(f.get("severity")))
            lines.append(f"- **[{sev}] {f.get('title')}**")
            if f.get("evidence"):
                lines.append(f"  - 证据：{f.get('evidence')}")
            if f.get("impact"):
                lines.append(f"  - 影响：{f.get('impact')}")
            if f.get("recommendation"):
                lines.append(f"  - 建议：{f.get('recommendation')}")
        lines.append("")

    ai = scored.get("ai_visibility") or {}
    if ai:
        lines.extend(["## 6. AI 可见性（可引用性检查）", ""])
        lines.append(f"**AI 可引用性得分：{ai.get('score') if ai.get('score') is not None else '未检测'} / 100**")
        lines.append("")
        lines.append(f"> {ai.get('note') or ''}")
        lines.append("")
        lines.extend(["| 检查项 | 结果 | 证据 | 建议 |", "|---|---|---|---|"])
        status_cn = {"pass": "通过", "warn": "注意", "fail": "未通过", "unknown": "未检测"}
        for c in ai.get("checks") or []:
            lines.append(
                f"| {c.get('name')} | {status_cn.get(c.get('status'), c.get('status'))} "
                f"| {str(c.get('evidence') or '').replace('|', '/')} "
                f"| {str(c.get('recommendation') or '').replace('|', '/')} |"
            )
        lines.append("")

    lines.extend(
        [
            "## 7. 说明",
            "",
            "- 本报告由 JG-SEO（极光效能部）模板生成，不调用外部大模型。",
            "- 检查只读：不登录目标站，不提交表单，不提交 IndexNow，不修改对方配置。",
            "- 下载与展示均按任务编号隔离，不暴露服务器任意路径。",
            "",
        ]
    )
    return "\n".join(lines)


def build_action_plan(task_id: str, scored: dict[str, Any], generated_at: str) -> str:
    meta = scored.get("meta") or {}
    findings = [f for f in (scored.get("findings") or []) if f.get("severity") in ("critical", "high", "medium", "low")]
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
        "| # | 任务 | 优先级 | 证据摘要 | 建议 | 验证 |",
        "|---|---|---|---|---|---|",
    ]
    n = 0
    for f in findings:
        if f.get("severity") not in ("critical", "high"):
            continue
        n += 1
        pri = "严重" if f.get("severity") == "critical" else "高"
        ev = (f.get("evidence") or "")[:120].replace("|", "/")
        lines.append(
            f"| {n} | {f.get('title')} | {pri} | {ev} | {f.get('recommendation')} | 修复后再跑一次本站审计，确认该条消失或降级 |"
        )
    if n == 0:
        lines.append("| 1 | 暂无严重/高优先级项 | — | — | 保持巡检 | — |")

    lines.extend(
        [
            "",
            "## 策略性投入（2–8 周）",
            "",
            "| # | 任务 | 优先级 | 建议 | 验证 |",
            "|---|---|---|---|---|",
        ]
    )
    m = 0
    for f in findings:
        if f.get("severity") not in ("medium", "low"):
            continue
        m += 1
        pri = "中" if f.get("severity") == "medium" else "低"
        lines.append(f"| {m} | {f.get('title')} | {pri} | {f.get('recommendation')} | 对比页查看是否仍在 |")
    if m == 0:
        lines.append("| 1 | 持续优化内容与结构化数据 | 中 | 按巡检对比结果迭代 | 对比页 |")

    lines.extend(
        [
            "",
            "## 30 天复查",
            "",
            "- 对同一网址再跑一次手动审计，对比健康分与 7 类得分。",
            "- 抽查原先 noindex / 薄内容 / 性能相关 URL 是否改善。",
            "- 需要持续观察的站点打开定时巡检，在对比页查看新增与消失的问题。",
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
        "body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; max-width: 920px; margin: 24px auto; padding: 0 16px; color: #1f2937; line-height: 1.65; }\n"
        "table { border-collapse: collapse; width: 100%; margin: 12px 0; font-size: 0.95rem; }\n"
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
