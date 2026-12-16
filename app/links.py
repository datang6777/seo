from __future__ import annotations

"""外链分析基础版。

已实现：出站链接分析——抓首页 + sitemap 样本页，统计出站域名、nofollow 比例、
死链抽查。
入站外链：没有外链数据库做不了全量。Common Crawl 索引查询作为尽力实现，
返回的是该域名在 CC 索引中的抓取样本（不是入站外链数），页面明确标注；
失败降级为「数据源未配置/查询失败」。
"""

from collections import Counter
from typing import Any, Optional
from urllib.parse import urljoin, urlparse

import requests

from .config import Settings
from .safety import validate_public_http_url
from .tracking import UA, domain_matches, host_of, safe_get


def extract_links(html_text: str, base_url: str) -> list[dict[str, Any]]:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html_text or "", "lxml")
    out = []
    for a in soup.find_all("a", href=True):
        href = (a.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        absolute = urljoin(base_url, href)
        if not absolute.startswith(("http://", "https://")):
            continue
        rel = " ".join(a.get("rel") or []).lower()
        out.append({
            "url": absolute,
            "host": host_of(absolute),
            "anchor": a.get_text(strip=True)[:80],
            "nofollow": "nofollow" in rel,
            "rel": rel,
        })
    return out


def summarize_outbound(pages: list[dict[str, Any]], site_host: str) -> dict[str, Any]:
    """pages: [{url, links:[...]}]。纯函数，可单测。"""
    outbound, internal = [], []
    for page in pages:
        for link in page.get("links") or []:
            if domain_matches(link["host"], site_host):
                internal.append(link)
            else:
                outbound.append({**link, "from_page": page.get("url")})
    domain_counter = Counter(l["host"] for l in outbound)
    nofollow = sum(1 for l in outbound if l.get("nofollow"))
    return {
        "pages_sampled": len(pages),
        "internal_links": len(internal),
        "outbound_links": len(outbound),
        "outbound_domains": [
            {"host": host, "count": count,
             "nofollow": sum(1 for l in outbound if l["host"] == host and l.get("nofollow"))}
            for host, count in domain_counter.most_common(50)
        ],
        "nofollow_count": nofollow,
        "nofollow_ratio": round(nofollow / len(outbound), 3) if outbound else 0,
        "outbound_sample": outbound[:100],
    }


def _sitemap_sample_urls(settings: Settings, base_url: str, limit: int) -> list[str]:
    try:
        resp, _ = safe_get(urljoin(base_url, "/sitemap.xml"), settings, timeout=15)
        if resp.status_code != 200:
            return []
        import re
        locs = re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", resp.text or "")
        # 跳过子 sitemap 本身
        pages = [u for u in locs if not u.endswith(".xml")]
        return pages[:limit]
    except Exception:
        return []


def _dead_check(settings: Settings, urls: list[str], limit: int) -> list[dict[str, Any]]:
    results = []
    for url in urls[:limit]:
        check = validate_public_http_url(url, settings)
        if not check.ok:
            results.append({"url": url, "status": None, "ok": False, "note": f"地址校验未通过：{check.reason}"})
            continue
        try:
            resp = requests.head(url, timeout=10, allow_redirects=True,
                                 headers={"User-Agent": UA})
            if resp.status_code in (403, 405):
                resp = requests.get(url, timeout=10, allow_redirects=True,
                                    headers={"User-Agent": UA}, stream=True)
                resp.close()
            results.append({"url": url, "status": resp.status_code,
                            "ok": resp.status_code < 400, "note": ""})
        except Exception as exc:  # noqa: BLE001
            results.append({"url": url, "status": None, "ok": False, "note": str(exc)[:200]})
    return results


def common_crawl_sample(settings: Settings, domain: str) -> dict[str, Any]:
    """Common Crawl 索引尽力查询：域名抓取样本（非入站外链）。失败降级标注。"""
    if not settings.common_crawl_enabled:
        return {"configured": False, "label": "入站外链数据源未配置（COMMON_CRAWL_ENABLED=false）",
                "samples": [], "capture_count": None}
    try:
        # 取最新索引名
        idx_resp = requests.get("https://index.commoncrawl.org/collinfo.json",
                                timeout=15, headers={"User-Agent": UA})
        idx_resp.raise_for_status()
        collections = idx_resp.json()
        index_name = collections[0]["id"] if collections else "CC-MAIN-2024-51"
        resp = requests.get(
            f"https://index.commoncrawl.org/{index_name}-index",
            params={"url": f"{domain}/*", "output": "json", "limit": 20},
            timeout=25, headers={"User-Agent": UA},
        )
        if resp.status_code == 404:
            return {"configured": True, "index": index_name, "capture_count": 0, "samples": [],
                    "label": f"Common Crawl 最新索引（{index_name}）中未找到该域名抓取记录"}
        resp.raise_for_status()
        samples = []
        for line in (resp.text or "").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                import json
                item = json.loads(line)
                samples.append({"url": item.get("url"), "timestamp": item.get("timestamp"),
                                "status": item.get("status")})
            except Exception:
                continue
        return {"configured": True, "index": index_name,
                "capture_count": len(samples), "samples": samples[:20],
                "label": f"Common Crawl 索引（{index_name}）抓取样本（前 20 条，非入站外链数）"}
    except Exception as exc:  # noqa: BLE001
        return {"configured": False, "samples": [], "capture_count": None,
                "label": f"入站外链数据源查询失败（Common Crawl 不可达）：{str(exc)[:200]}"}


def analyze_links(settings: Settings, url: str) -> dict[str, Any]:
    """出站链接分析 + 入站尽力样本。url 须已过 SSRF 校验。"""
    site_host = host_of(url)
    pages: list[dict[str, Any]] = []
    errors: list[str] = []
    resp, final_url = safe_get(url, settings, timeout=25)
    pages.append({"url": final_url, "links": extract_links(resp.text or "", final_url)})
    sample_limit = max(0, int(settings.link_sample_pages or 0))
    for sample_url in _sitemap_sample_urls(settings, url, sample_limit):
        if sample_url.rstrip("/") == final_url.rstrip("/"):
            continue
        check = validate_public_http_url(sample_url, settings)
        if not check.ok:
            continue
        try:
            sresp, sfinal = safe_get(sample_url, settings, timeout=20)
            pages.append({"url": sfinal, "links": extract_links(sresp.text or "", sfinal)})
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{sample_url}: {exc}"[:200])
    summary = summarize_outbound(pages, site_host)
    outbound_urls = []
    seen = set()
    for link in summary["outbound_sample"]:
        if link["url"] not in seen:
            seen.add(link["url"])
            outbound_urls.append(link["url"])
    dead = _dead_check(settings, outbound_urls, max(0, int(settings.link_dead_check_limit or 0)))
    summary["dead_check"] = dead
    summary["dead_count"] = sum(1 for d in dead if not d["ok"])
    summary["errors"] = errors
    summary["inbound"] = common_crawl_sample(settings, site_host)
    summary["note"] = ("出站链接分析为实测数据；入站外链无数据库，"
                       "Common Crawl 仅提供抓取样本，不代表入站外链数量。")
    return summary
