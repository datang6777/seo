from __future__ import annotations

"""小工具矩阵的纯逻辑：meta 检查、robots 解析/生成、sitemap 检查、
关键词密度、链接提取。网络抓取在 main 路由层做并带 SSRF 校验。"""

import re
from collections import Counter
from typing import Any
from urllib.parse import urljoin

from .links import extract_links
from .tracking import host_of


def check_meta(title: str, description: str, url: str = "") -> dict[str, Any]:
    title = (title or "").strip()
    description = (description or "").strip()
    issues = []
    if not title:
        issues.append({"level": "high", "text": "标题为空"})
    elif len(title) < 15:
        issues.append({"level": "medium", "text": f"标题偏短（{len(title)} 字符），建议 15–60 字符"})
    elif len(title) > 60:
        issues.append({"level": "medium", "text": f"标题偏长（{len(title)} 字符），搜索结果可能截断，建议 ≤60 字符"})
    if not description:
        issues.append({"level": "high", "text": "meta description 为空"})
    elif len(description) < 70:
        issues.append({"level": "low", "text": f"描述偏短（{len(description)} 字符），建议 120–160 字符"})
    elif len(description) > 160:
        issues.append({"level": "medium", "text": f"描述偏长（{len(description)} 字符），建议 ≤160 字符"})
    # 像素宽度粗估：中文约 14px，英文约 7px（标题 20px 字号量级）
    def px(text: str, cn: float, en: float) -> int:
        return int(sum(cn if "\u4e00" <= c <= "\u9fff" else en for c in text))
    return {
        "title": title, "description": description, "url": url,
        "title_chars": len(title), "desc_chars": len(description),
        "title_px": px(title, 20, 10), "desc_px": px(description, 14, 7),
        "title_truncated": px(title, 20, 10) > 580,
        "desc_truncated": px(description, 14, 7) > 920,
        "issues": issues,
    }


def parse_robots(text: str) -> dict[str, Any]:
    groups: list[dict[str, Any]] = []
    agents: list[str] = []
    rules: list[dict[str, str]] = []
    sitemaps: list[str] = []
    seen_rule = False
    for raw in (text or "").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        key, _, value = line.partition(":")
        key, value = key.strip().lower(), value.strip()
        if key == "user-agent":
            if seen_rule:
                groups.append({"agents": agents, "rules": rules})
                agents, rules, seen_rule = [], [], False
            agents.append(value)
        elif key in ("disallow", "allow", "crawl-delay"):
            rules.append({"type": key, "value": value})
            seen_rule = True
        elif key == "sitemap":
            sitemaps.append(value)
    if agents:
        groups.append({"agents": agents, "rules": rules})
    issues = []
    for g in groups:
        if any(r["type"] == "disallow" and r["value"] == "/" for r in g["rules"]):
            issues.append(f"User-agent: {', '.join(g['agents'])} 存在 Disallow: /（全站禁止抓取）")
    if not sitemaps:
        issues.append("未声明 Sitemap 地址")
    if not groups:
        issues.append("未解析到任何 User-agent 分组")
    return {"groups": groups, "sitemaps": sitemaps, "issues": issues}


def generate_robots(*, sitemap_url: str = "", disallow_paths: str = "",
                    block_ai_bots: bool = False, allow_all: bool = True) -> str:
    lines = ["User-agent: *"]
    paths = [p.strip() for p in (disallow_paths or "").splitlines() if p.strip()]
    if paths:
        for p in paths:
            lines.append(f"Disallow: {p if p.startswith('/') else '/' + p}")
    elif allow_all:
        lines.append("Allow: /")
    if block_ai_bots:
        lines.append("")
        for bot in ("GPTBot", "ClaudeBot", "PerplexityBot", "CCBot", "Bytespider"):
            lines.append(f"User-agent: {bot}")
            lines.append("Disallow: /")
            lines.append("")
    if sitemap_url.strip():
        lines.append("")
        lines.append(f"Sitemap: {sitemap_url.strip()}")
    return "\n".join(lines).strip() + "\n"


def parse_sitemap(text: str) -> dict[str, Any]:
    locs = re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", text or "")
    is_index = "<sitemapindex" in (text or "")
    hosts = Counter(host_of(u) for u in locs if u.startswith("http"))
    issues = []
    if not locs:
        issues.append("未解析到任何 <loc> 地址")
    if len(locs) > 50000:
        issues.append(f"单文件 URL 数 {len(locs)} 超过 50000 上限，应拆分 sitemap 索引")
    non_http = [u for u in locs if not u.startswith("http")]
    if non_http:
        issues.append(f"有 {len(non_http)} 个非 http(s) 地址")
    return {
        "is_index": is_index, "url_count": len(locs),
        "sample": locs[:20], "hosts": [{"host": h, "count": c} for h, c in hosts.most_common(10)],
        "issues": issues,
    }


def keyword_density(text: str, keyword: str = "") -> dict[str, Any]:
    text = text or ""
    cn_chars = [c for c in text if "\u4e00" <= c <= "\u9fff"]
    words = re.findall(r"[A-Za-z][A-Za-z0-9'-]*", text.lower())
    total_units = len(cn_chars) + len(words)
    result: dict[str, Any] = {
        "chars": len(text), "cn_chars": len(cn_chars), "en_words": len(words),
        "total_units": total_units,
    }
    keyword = (keyword or "").strip()
    if keyword:
        count = text.lower().count(keyword.lower())
        kw_units = len([c for c in keyword if "\u4e00" <= c <= "\u9fff"]) + len(
            re.findall(r"[A-Za-z][A-Za-z0-9'-]*", keyword.lower()))
        density = (count * max(kw_units, 1) / total_units * 100) if total_units else 0
        result.update({"keyword": keyword, "count": count, "density": round(density, 2)})
        if density > 5:
            result["advice"] = "密度偏高（>5%），有堆砌风险，建议自然分布"
        elif density >= 1:
            result["advice"] = "密度在常见合理区间（1%–5%）"
        elif count:
            result["advice"] = "密度偏低，可在标题/首段/小标题自然增加"
        else:
            result["advice"] = "正文中未出现该关键词"
    # 高频词（英文词 + 中文二字组粗估）
    bigrams = Counter("".join(cn_chars[i:i + 2]) for i in range(len(cn_chars) - 1))
    result["top_en"] = [{"word": w, "count": c} for w, c in Counter(words).most_common(15) if len(w) > 2]
    result["top_cn"] = [{"word": w, "count": c} for w, c in bigrams.most_common(15) if c >= 2]
    return result


def extract_page_meta(html_text: str, base_url: str) -> dict[str, Any]:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html_text or "", "lxml")

    def meta_content(**attrs) -> str:
        tag = soup.find("meta", attrs=attrs)
        return (tag.get("content") or "").strip() if tag else ""

    og = {
        "title": meta_content(property="og:title"),
        "description": meta_content(property="og:description"),
        "image": meta_content(property="og:image"),
        "url": meta_content(property="og:url"),
        "type": meta_content(property="og:type"),
        "site_name": meta_content(property="og:site_name"),
    }
    if og["image"]:
        og["image"] = urljoin(base_url, og["image"])
    canonical_tag = soup.find("link", attrs={"rel": "canonical"})
    return {
        "title": (soup.title.string or "").strip() if soup.title else "",
        "description": meta_content(name="description"),
        "canonical": (canonical_tag.get("href") or "") if canonical_tag else "",
        "og": og,
        "twitter_card": meta_content(name="twitter:card"),
        "issues": [f"缺少 og:{k}" for k in ("title", "description", "image") if not og[k]],
    }
