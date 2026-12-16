from __future__ import annotations

"""AI 可见性（可引用性）检查。

诚实边界：这里检查的是「AI 爬虫能否抓到、能否理解、内容是否便于引用」，
不是 ChatGPT/Perplexity 等产品的实际引用情况——实际引用没有公开数据源，
本站不声称能查。页面与报告均按「AI 可引用性检查」标注。
"""

import json
import re
from typing import Any, Optional
from urllib.parse import urlparse

AI_BOTS = [
    "GPTBot", "OAI-SearchBot", "ChatGPT-User", "ClaudeBot", "Claude-Web",
    "anthropic-ai", "PerplexityBot", "Perplexity-User", "Google-Extended",
    "CCBot", "Bytespider", "Applebot-Extended", "meta-externalagent",
]

STATUS_SCORE = {"pass": 1.0, "warn": 0.5, "fail": 0.0}


def parse_robots_ai_bots(robots_text: Optional[str]) -> dict[str, str]:
    """解析 robots.txt 中各 AI 爬虫的放行情况。

    返回 {bot: 'allowed'|'blocked'|'partial'|'default'}；
    default = 未单独声明，遵循 * 分组（或无限制）。
    """
    result = {bot: "default" for bot in AI_BOTS}
    if not robots_text:
        return result
    # 切分分组：连续的 User-agent 行 + 其后的规则行
    groups: list[tuple[list[str], list[tuple[str, str]]]] = []
    agents: list[str] = []
    rules: list[tuple[str, str]] = []
    seen_rule = False
    for raw_line in robots_text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        key, _, value = line.partition(":")
        key, value = key.strip().lower(), value.strip()
        if key == "user-agent":
            if seen_rule:
                groups.append((agents, rules))
                agents, rules, seen_rule = [], [], False
            agents.append(value)
        elif key in ("disallow", "allow"):
            rules.append((key, value))
            seen_rule = True
    if agents:
        groups.append((agents, rules))

    def group_state(rules: list[tuple[str, str]]) -> str:
        disallows = [v for k, v in rules if k == "disallow" and v]
        allows = [v for k, v in rules if k == "allow" and v]
        if any(v == "/" for v in disallows) and not allows:
            return "blocked"
        if disallows:
            return "partial"
        return "allowed"

    star_state = None
    for agents, rules in groups:
        lowered = [a.lower() for a in agents]
        if "*" in lowered:
            star_state = group_state(rules)
        for bot in AI_BOTS:
            if bot.lower() in lowered:
                result[bot] = group_state(rules)
    if star_state in ("blocked", "partial"):
        for bot, state in result.items():
            if state == "default":
                result[bot] = star_state
    return result


def collect_html_signals(html_text: str) -> dict[str, Any]:
    """从首页 HTML 提取 AI 可引用性信号（结构化数据/FAQ/列表/定义段等）。"""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html_text or "", "lxml")
    schema_types: list[str] = []
    schema_invalid = 0
    for tag in soup.find_all("script", attrs={"type": "application/ld+json"}):
        try:
            data = json.loads(tag.string or "{}")
        except Exception:
            schema_invalid += 1
            continue
        stack = [data]
        while stack:
            item = stack.pop()
            if isinstance(item, dict):
                t = item.get("@type")
                if isinstance(t, str):
                    schema_types.append(t)
                elif isinstance(t, list):
                    schema_types.extend(str(x) for x in t)
                stack.extend(item.values())
            elif isinstance(item, list):
                stack.extend(item)

    text = soup.get_text(" ", strip=True)
    headings = [h.get_text(strip=True) for h in soup.find_all(["h1", "h2", "h3"]) if h.get_text(strip=True)]
    question_headings = [h for h in headings if h.endswith(("?", "？")) or re.search(r"(是什么|如何|怎么|为什么|哪些|多少钱)", h)]
    list_items = len(soup.find_all("li"))
    definition_lists = len(soup.find_all("dl"))
    tables = len(soup.find_all("table"))
    # 定义段：短句式「X 是/指/即 …」出现在段落开头
    definition_paras = 0
    for p in soup.find_all("p")[:80]:
        t = p.get_text(strip=True)
        if 10 <= len(t) <= 300 and re.match(r"^[^，。；]{2,30}(是|是指|即|指的是)", t):
            definition_paras += 1
    author = soup.find("meta", attrs={"name": "author"})
    published = soup.find("meta", attrs={"property": "article:published_time"}) or soup.find(
        "meta", attrs={"name": "date"})
    robots_meta = soup.find("meta", attrs={"name": "robots"})
    noindex = bool(robots_meta and "noindex" in (robots_meta.get("content") or "").lower())
    word_count = len(text.split()) + len([c for c in text if "\u4e00" <= c <= "\u9fff"]) // 2
    return {
        "schema_types": sorted(set(schema_types)),
        "schema_invalid": schema_invalid,
        "has_faq_schema": "FAQPage" in schema_types,
        "question_headings": question_headings[:10],
        "list_items": list_items,
        "definition_lists": definition_lists,
        "tables": tables,
        "definition_paras": definition_paras,
        "has_author": bool(author and (author.get("content") or "").strip()),
        "has_published_date": bool(published and (published.get("content") or "").strip()),
        "noindex": noindex,
        "word_count": word_count,
        "headings_count": len(headings),
    }


def _check(cid, name, status, evidence, recommendation, weight):
    return {"id": cid, "name": name, "status": status, "evidence": evidence,
            "recommendation": recommendation, "weight": weight}


def compute_ai_visibility(raw: dict[str, Any]) -> dict[str, Any]:
    """基于审计 raw 结果计算 AI 可引用性得分与检查项。

    raw 可含：ai_signals（runner 收集）、agentic、crawl、page_checks。
    无信号的检查项标 unknown，不计入得分（不造假）。
    """
    signals: dict[str, Any] = dict(raw.get("ai_signals") or {})
    agentic = raw.get("agentic") if isinstance(raw.get("agentic"), dict) else {}
    agentic_checks = {c.get("id"): c for c in (agentic.get("checks") or []) if isinstance(c, dict)}

    # llms.txt 状态：优先 runner 信号，其次 agentic 检查
    llms_status = signals.get("llms_status")
    if llms_status is None and "llms-txt" in agentic_checks:
        ev = agentic_checks["llms-txt"].get("evidence") or {}
        llms_status = ev.get("status")
        if agentic_checks["llms-txt"].get("status") == "pass":
            llms_status = 200

    robots_text = signals.get("robots_text")
    bots = parse_robots_ai_bots(robots_text) if robots_text is not None else None

    html_sig = signals.get("html") or {}
    # 全量模式 crawl 兜底：schema 覆盖率
    crawl = raw.get("crawl") if isinstance(raw.get("crawl"), dict) else {}
    pages = crawl.get("pages") if isinstance(crawl.get("pages"), list) else []
    schema_coverage = None
    if pages:
        with_schema = sum(1 for p in pages if isinstance(p, dict) and (p.get("schema_types") or []))
        schema_coverage = with_schema / max(len(pages), 1)

    checks: list[dict[str, Any]] = []

    # 1) llms.txt
    if llms_status is None:
        checks.append(_check("llms-txt", "llms.txt 站点说明文件", "unknown",
                             "本次审计未探测 /llms.txt", "提供 /llms.txt 说明站点结构与关键页面", 15))
    elif llms_status == 200:
        checks.append(_check("llms-txt", "llms.txt 站点说明文件", "pass",
                             "/llms.txt 返回 HTTP 200", "保持内容与站点结构同步更新", 15))
    else:
        checks.append(_check("llms-txt", "llms.txt 站点说明文件", "fail",
                             f"/llms.txt 返回 HTTP {llms_status}",
                             "增加 /llms.txt，列出站点简介与关键页面链接，帮助 AI 理解站点", 15))

    # 2) AI 爬虫放行
    if bots is None:
        checks.append(_check("ai-bots", "robots 对 AI 爬虫放行", "unknown",
                             "本次审计未拿到 robots.txt 原文",
                             "确认 GPTBot/ClaudeBot/PerplexityBot 等未被 Disallow: / 全站拦截", 20))
    else:
        blocked = [b for b, s in bots.items() if s == "blocked"]
        partial = [b for b, s in bots.items() if s == "partial"]
        if blocked:
            checks.append(_check("ai-bots", "robots 对 AI 爬虫放行", "fail",
                                 f"被全站拦截：{', '.join(blocked)}",
                                 "若希望被 AI 引用，放行对应爬虫（或只拦截后台/隐私路径）", 20))
        elif partial:
            checks.append(_check("ai-bots", "robots 对 AI 爬虫放行", "warn",
                                 f"部分路径受限：{', '.join(partial)}",
                                 "确认受限路径不含核心内容页", 20))
        else:
            checks.append(_check("ai-bots", "robots 对 AI 爬虫放行", "pass",
                                 "未发现 AI 爬虫被全站拦截", "保持现状；如需表达训练偏好可声明 Content-Signal", 20))

    # 3) 结构化数据
    schema_types = html_sig.get("schema_types") or []
    if schema_coverage is not None:
        if schema_coverage >= 0.5:
            st, ev = "pass", f"爬取页面结构化数据覆盖率 {schema_coverage:.0%}"
        elif schema_coverage >= 0.2:
            st, ev = "warn", f"爬取页面结构化数据覆盖率仅 {schema_coverage:.0%}"
        else:
            st, ev = "fail", f"爬取页面结构化数据覆盖率仅 {schema_coverage:.0%}"
        checks.append(_check("schema", "结构化数据完整度", st, ev,
                             "在关键模板补 JSON-LD（Organization/WebSite/Article/FAQPage 等）", 20))
    elif html_sig:
        if schema_types:
            checks.append(_check("schema", "结构化数据完整度", "pass",
                                 f"首页含 JSON-LD 类型：{', '.join(schema_types[:8])}",
                                 "确保各模板页都有匹配类型的结构化数据", 20))
        else:
            checks.append(_check("schema", "结构化数据完整度", "fail",
                                 "首页未见 JSON-LD 结构化数据",
                                 "补充 Organization/WebSite 等 JSON-LD，帮助 AI 理解实体", 20))
    else:
        checks.append(_check("schema", "结构化数据完整度", "unknown",
                             "本次审计未收集首页结构化数据信号", "补充 JSON-LD 结构化数据", 20))

    # 4) 可引用内容结构（FAQ/问答标题/列表/定义段）
    if html_sig:
        points = []
        if html_sig.get("has_faq_schema"):
            points.append("FAQPage 结构化数据")
        if html_sig.get("question_headings"):
            points.append(f"问答式标题 {len(html_sig['question_headings'])} 个")
        if (html_sig.get("list_items") or 0) >= 5:
            points.append(f"列表项 {html_sig['list_items']} 个")
        if (html_sig.get("definition_paras") or 0) >= 1 or (html_sig.get("definition_lists") or 0) >= 1:
            points.append("定义式段落/定义列表")
        if len(points) >= 2:
            st = "pass"
        elif len(points) == 1:
            st = "warn"
        else:
            st = "fail"
        checks.append(_check("quotable", "可引用内容结构", st,
                             "；".join(points) if points else "未见 FAQ/问答标题/列表/定义段等易引用结构",
                             "用问答标题、列表、定义句组织核心内容，AI 更容易摘引", 20))
    else:
        checks.append(_check("quotable", "可引用内容结构", "unknown",
                             "本次审计未收集首页内容结构信号",
                             "用问答标题、列表、定义句组织核心内容", 20))

    # 5) 正文可抓取（noindex / 薄内容 / JS 渲染）
    server_rendered = agentic_checks.get("server-rendered") or {}
    if html_sig.get("noindex"):
        checks.append(_check("crawlable", "正文可被 AI 抓取", "fail",
                             "首页 meta robots 带 noindex",
                             "移除 noindex，否则 AI 与搜索都不会引用该页", 15))
    elif str(server_rendered.get("status")) == "fail":
        checks.append(_check("crawlable", "正文可被 AI 抓取", "fail",
                             "主要正文依赖 JavaScript 渲染",
                             "让关键文案出现在原始 HTML 中（SSR/预渲染）", 15))
    elif html_sig and (html_sig.get("word_count") or 0) < 80:
        checks.append(_check("crawlable", "正文可被 AI 抓取", "warn",
                             f"首页可见正文约 {html_sig.get('word_count')} 词，偏薄",
                             "补充独有正文，给 AI 可引用的实质内容", 15))
    elif html_sig or server_rendered:
        checks.append(_check("crawlable", "正文可被 AI 抓取", "pass",
                             "首页正文在原始 HTML 中可见且未 noindex", "保持 SSR 与可索引状态", 15))
    else:
        checks.append(_check("crawlable", "正文可被 AI 抓取", "unknown",
                             "本次审计未收集正文信号", "确保正文 SSR 且未 noindex", 15))

    # 6) 作者/日期等可信信号
    if html_sig:
        has_author = bool(html_sig.get("has_author"))
        has_date = bool(html_sig.get("has_published_date"))
        if has_author and has_date:
            st, ev = "pass", "首页含作者与发布时间信号"
        elif has_author or has_date:
            st, ev = "warn", f"作者信号{'有' if has_author else '无'}，发布时间信号{'有' if has_date else '无'}"
        else:
            st, ev = "warn", "首页未见作者/发布时间 meta 信号"
        checks.append(_check("trust", "作者与时间等可信信号", st, ev,
                             "补充 author 与 article:published_time 等信号", 10))
    else:
        checks.append(_check("trust", "作者与时间等可信信号", "unknown",
                             "本次审计未收集作者/时间信号", "补充作者与发布时间信号", 10))

    known = [c for c in checks if c["status"] in STATUS_SCORE]
    total_weight = sum(c["weight"] for c in known)
    score = None
    if total_weight:
        score = int(round(sum(STATUS_SCORE[c["status"]] * c["weight"] for c in known) / total_weight * 100))
    return {
        "score": score,
        "checks": checks,
        "ai_bots": bots,
        "note": "AI 可引用性检查：评估 AI 爬虫可抓取性与内容可引用结构，不代表 ChatGPT/Perplexity 等产品的实际引用情况（无公开数据源）。",
    }
