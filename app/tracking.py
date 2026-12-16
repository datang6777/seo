from __future__ import annotations

"""关键词排名跟踪 + 收录监控的数据获取层。

诚实边界：
- 配了 SERP API（SERP_API_ENDPOINT）走 API，这是推荐的稳定方式；
- 没配 API 且开启 SERP_SCRAPE_ENABLED 时，尽力抓取公开搜索结果页解析排名，
  不稳定、可能被搜索引擎拦截/验证码，结果标注来源为「公开页抓取（不稳定）」；
- 两者都没配：记录 status=unconfigured，页面显示「未配置数据源」，不造假数据。
- 收录量：GSC 配了 token 走官方 sitemaps 接口（已索引数）；
  百度无公开收录量 API，token 仅预留；开启 INDEX_SCRAPE_ENABLED 时用
  site: 查询尽力估算并明确标注「估算值」。
"""

import re
import time
from typing import Any, Optional
from urllib.parse import quote_plus, unquote, urljoin, urlparse

import requests

from .config import Settings
from .safety import validate_redirect_url

UA = "JG-SEO/0.2 (+internal audit; read-only)"
SCRAPE_MIN_INTERVAL_SEC = 3.0
_last_scrape_at = [0.0]


def _throttle() -> None:
    wait = SCRAPE_MIN_INTERVAL_SEC - (time.time() - _last_scrape_at[0])
    if wait > 0:
        time.sleep(wait)
    _last_scrape_at[0] = time.time()


def safe_get(url: str, settings: Settings, timeout: int = 20, headers: Optional[dict] = None):
    """带 SSRF 复检的 GET：每跳跳转重新校验。返回 (response, final_url)。"""
    current = url
    for _ in range(6):
        check = validate_redirect_url(current, settings)
        if not check.ok:
            raise RuntimeError(f"地址校验未通过：{check.reason}")
        resp = requests.get(
            current, timeout=timeout, allow_redirects=False,
            headers={"User-Agent": UA, **(headers or {})},
        )
        if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("Location"):
            current = urljoin(current, resp.headers["Location"])
            continue
        return resp, current
    raise RuntimeError("跳转次数过多")


def host_of(url: str) -> str:
    return (urlparse(url).hostname or "").lower()


def domain_matches(found_host: str, target_host: str) -> bool:
    found_host = found_host.lower().removeprefix("www.")
    target_host = target_host.lower().removeprefix("www.")
    return found_host == target_host or found_host.endswith("." + target_host)


def parse_serp_results(html_text: str, engine: str) -> list[str]:
    """从搜索结果页 HTML 提取自然结果 URL 列表（尽力解析，结构变化即失效）。"""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html_text or "", "lxml")
    urls: list[str] = []
    if engine == "baidu":
        for block in soup.select("div.result, div.c-container, div.result-op"):
            a = block.find("a", href=True)
            if not a:
                continue
            href = a["href"]
            mu = block.get("mu") or a.get("mu") or ""
            target = mu if isinstance(mu, str) and mu.startswith("http") else href
            if target.startswith("http") and "baidu.com" not in host_of(target):
                urls.append(target)
    else:
        for a in soup.select("a[href]"):
            href = a["href"]
            if href.startswith("/url?q="):
                href = unquote(href[len("/url?q="):].split("&")[0])
            if not href.startswith("http"):
                continue
            host = host_of(href)
            if not host or "google." in host or host.endswith("gstatic.com"):
                continue
            if not a.find(["h3"]) and len(a.get_text(strip=True)) < 8:
                continue
            urls.append(href)
    seen, out = set(), []
    for u in urls:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def find_position(results: list[str], target_host: str, target_url: str = "") -> tuple[Optional[int], str]:
    """在结果列表里找目标站排名（1 起）。target_url 给定时优先精确匹配该页。"""
    if target_url:
        norm = target_url.rstrip("/")
        for i, u in enumerate(results, 1):
            if u.rstrip("/") == norm:
                return i, u
    for i, u in enumerate(results, 1):
        if domain_matches(host_of(u), target_host):
            return i, u
    return None, ""


def parse_index_count(html_text: str, engine: str) -> Optional[int]:
    """从 site: 查询结果页解析收录量估算值。解析不到返回 None。"""
    text = re.sub(r"<[^>]+>", " ", html_text or "")
    text = text.replace(",", "").replace("，", "")
    patterns = [
        r"找到相关结果约\s*([\d]+)\s*个",
        r"百度为您找到相关结果约\s*([\d]+)个",
        r"About\s+([\d]+)\s+results",
        r"约有\s*([\d]+)\s*项符合",
        r"([\d]+)\s*个结果",
    ]
    for pat in patterns:
        m = re.search(pat, text)
        if m:
            try:
                return int(m.group(1))
            except ValueError:
                continue
    return None


def rank_datasource_status(settings: Settings) -> dict[str, Any]:
    if settings.serp_api_endpoint.strip():
        return {"configured": True, "source": "serp_api", "label": "SERP API（已配置）"}
    if settings.serp_scrape_enabled:
        return {"configured": True, "source": "scrape", "label": "公开搜索页抓取（不稳定，可能被拦截）"}
    return {"configured": False, "source": "",
            "label": "未配置数据源：请在 config.env 配置 SERP_API_ENDPOINT，或开启 SERP_SCRAPE_ENABLED 尽力抓取"}


def _rank_via_api(settings: Settings, keyword: str, engine: str, domain: str, target_url: str):
    endpoint = settings.serp_api_endpoint.strip()
    url = (endpoint.replace("{keyword}", quote_plus(keyword))
           .replace("{engine}", engine).replace("{domain}", domain))
    headers = {}
    if settings.serp_api_key.strip():
        headers["Authorization"] = f"Bearer {settings.serp_api_key.strip()}"
    resp = requests.get(url, timeout=30, headers={"User-Agent": UA, **headers})
    resp.raise_for_status()
    data = resp.json()
    if isinstance(data, dict) and data.get("position") is not None:
        return int(data["position"]), str(data.get("url") or ""), "SERP API"
    results = []
    items = data.get("results") if isinstance(data, dict) else data
    for item in items or []:
        if isinstance(item, str):
            results.append(item)
        elif isinstance(item, dict) and item.get("url"):
            results.append(str(item["url"]))
    pos, found = find_position(results, domain, target_url)
    return pos, found, "SERP API"


def _rank_via_scrape(settings: Settings, keyword: str, engine: str, domain: str, target_url: str):
    _throttle()
    if engine == "baidu":
        search_url = f"https://www.baidu.com/s?wd={quote_plus(keyword)}&rn=50"
    else:
        search_url = f"https://www.google.com/search?q={quote_plus(keyword)}&num=50&hl=zh-CN"
    resp, _ = safe_get(search_url, settings, timeout=25)
    if resp.status_code != 200:
        raise RuntimeError(f"搜索页返回 HTTP {resp.status_code}（可能被拦截）")
    html_text = resp.text or ""
    if any(x in html_text for x in ("验证码", "captcha", "unusual traffic", "安全验证")):
        raise RuntimeError("搜索页要求验证码，抓取被拦截")
    results = parse_serp_results(html_text, engine)
    if not results:
        raise RuntimeError("未能从搜索页解析出结果（页面结构可能已变化）")
    pos, found = find_position(results, domain, target_url)
    return pos, found, "公开页抓取（不稳定）"


def check_keyword_rank(settings: Settings, keyword_row: dict, site: dict) -> dict[str, Any]:
    """查一次排名，返回可直接入库的 dict。不抛异常，失败写 status/note。"""
    domain = host_of(site.get("url") or "")
    status = rank_datasource_status(settings)
    if not status["configured"]:
        return {"position": None, "found_url": "", "source": "", "status": "unconfigured",
                "note": status["label"]}
    try:
        if status["source"] == "serp_api":
            pos, found, source = _rank_via_api(
                settings, keyword_row["keyword"], keyword_row["engine"], domain,
                keyword_row.get("target_url") or "")
        else:
            pos, found, source = _rank_via_scrape(
                settings, keyword_row["keyword"], keyword_row["engine"], domain,
                keyword_row.get("target_url") or "")
    except Exception as exc:  # noqa: BLE001
        return {"position": None, "found_url": "", "source": status["source"],
                "status": "failed", "note": f"查询失败：{exc}"[:500]}
    note = "" if pos else "前 50 名内未找到该站点"
    return {"position": pos, "found_url": found, "source": source, "status": "ok", "note": note}


def index_datasource_status(settings: Settings) -> dict[str, Any]:
    parts = []
    if settings.gsc_access_token.strip() and settings.gsc_site_url.strip():
        parts.append("Google Search Console（已配置）")
    if settings.baidu_zz_token.strip():
        parts.append("百度搜索资源平台 token 已配置（百度无公开收录量 API，仅作接入预留）")
    if settings.index_scrape_enabled:
        parts.append("site: 查询尽力抓取（估算值，不稳定）")
    if not parts:
        return {"configured": False,
                "label": "未配置数据源：请在 config.env 配置 GSC_ACCESS_TOKEN+GSC_SITE_URL，或开启 INDEX_SCRAPE_ENABLED 尽力估算"}
    return {"configured": True, "label": "；".join(parts)}


def _index_via_gsc(settings: Settings) -> tuple[int, str]:
    """GSC sitemaps 接口：汇总各 sitemap 的已索引数（contents[].indexed）。"""
    from urllib.parse import quote
    site_url = quote(settings.gsc_site_url.strip(), safe="")
    resp = requests.get(
        f"https://www.googleapis.com/webmasters/v3/sites/{site_url}/sitemaps",
        timeout=30,
        headers={"Authorization": f"Bearer {settings.gsc_access_token.strip()}", "User-Agent": UA},
    )
    resp.raise_for_status()
    data = resp.json()
    total_indexed = 0
    seen = False
    for sm in data.get("sitemap") or []:
        for content in sm.get("contents") or []:
            if content.get("indexed") is not None:
                total_indexed += int(content["indexed"])
                seen = True
    if not seen:
        raise RuntimeError("GSC 未返回 sitemap 索引数据（确认站点已提交 sitemap 且 token 有权限）")
    return total_indexed, "Google Search Console（sitemap 已索引数）"


def _index_via_scrape(settings: Settings, domain: str, engine: str) -> tuple[int, str]:
    _throttle()
    query = f"site:{domain}"
    if engine == "baidu":
        search_url = f"https://www.baidu.com/s?wd={quote_plus(query)}"
    else:
        search_url = f"https://www.google.com/search?q={quote_plus(query)}&hl=zh-CN"
    resp, _ = safe_get(search_url, settings, timeout=25)
    if resp.status_code != 200:
        raise RuntimeError(f"搜索页返回 HTTP {resp.status_code}（可能被拦截）")
    count = parse_index_count(resp.text or "", engine)
    if count is None:
        raise RuntimeError("未能从搜索页解析收录量（可能被拦截或页面结构变化）")
    return count, "site: 查询估算值（不稳定）"


def check_index_count(settings: Settings, site: dict, engine: str) -> dict[str, Any]:
    """查一次收录量。engine: google/baidu。不抛异常。"""
    domain = host_of(site.get("url") or "")
    try:
        if engine == "google" and settings.gsc_access_token.strip() and settings.gsc_site_url.strip():
            count, source = _index_via_gsc(settings)
            return {"indexed_count": count, "source": source, "status": "ok", "note": ""}
        if settings.index_scrape_enabled:
            count, source = _index_via_scrape(settings, domain, engine)
            note = "估算值，仅供趋势参考"
            if engine == "baidu" and settings.baidu_zz_token.strip():
                note += "；百度 token 已配置但无公开收录量 API，仍用估算"
            return {"indexed_count": count, "source": source, "status": "ok", "note": note}
    except Exception as exc:  # noqa: BLE001
        return {"indexed_count": None, "source": "", "status": "failed",
                "note": f"查询失败：{exc}"[:500]}
    label = index_datasource_status(settings)["label"]
    if engine == "baidu" and settings.baidu_zz_token.strip():
        label = "百度无公开收录量查询 API，token 仅作接入预留；可开启 INDEX_SCRAPE_ENABLED 用 site: 估算"
    return {"indexed_count": None, "source": "", "status": "unconfigured", "note": label}


def run_keyword_check(settings: Settings, keyword_row: dict) -> dict[str, Any]:
    from . import db
    from .alerts import send_webhook

    with db.db_session(settings) as conn:
        site = db.get_site(conn, keyword_row["site_id"]) or {}
        prev = db.previous_rank(conn, keyword_row["id"])
    result = check_keyword_rank(settings, keyword_row, site)
    with db.db_session(settings) as conn:
        rid = db.record_rank(conn, keyword_row=keyword_row, **result)
        db.bump_keyword_next_run(
            conn, keyword_row["id"],
            keyword_row.get("interval_hours") or settings.rank_check_interval_hours)
    if (result["status"] == "ok" and result["position"] and prev and prev.get("position")
            and result["position"] - prev["position"] >= max(1, settings.rank_alert_drop)):
        send_webhook(
            settings,
            f"【排名下跌告警】{site.get('name') or site.get('url')}",
            f"关键词「{keyword_row['keyword']}」（{keyword_row['engine']}）排名 "
            f"{prev['position']} → {result['position']}（下跌 {result['position'] - prev['position']} 名）\n站点：{site.get('url')}",
        )
    result["id"] = rid
    return result


def run_index_check(settings: Settings, site: dict, engine: str) -> dict[str, Any]:
    from . import db
    from .alerts import send_webhook

    with db.db_session(settings) as conn:
        prev = db.previous_index_count(conn, site["id"], engine)
    result = check_index_count(settings, site, engine)
    with db.db_session(settings) as conn:
        rid = db.record_index_count(conn, site_id=site["id"], engine=engine, **result)
    if (result["status"] == "ok" and result["indexed_count"] is not None and prev
            and prev.get("indexed_count")):
        drop_ratio = 1 - result["indexed_count"] / prev["indexed_count"]
        if drop_ratio >= max(0.05, settings.index_alert_drop_ratio):
            send_webhook(
                settings,
                f"【收录骤降告警】{site.get('name') or site.get('url')}",
                f"{engine} 收录量 {prev['indexed_count']} → {result['indexed_count']}"
                f"（下降 {drop_ratio:.0%}，来源：{result['source']}）\n站点：{site.get('url')}",
            )
    result["id"] = rid
    return result


def run_due_tracking(settings: Settings) -> dict[str, int]:
    """worker 定时调用：跑到期关键词排名 + 开启巡检站点的收录检查。"""
    from datetime import datetime, timedelta

    from . import db

    counts = {"keywords": 0, "index": 0}
    with db.db_session(settings) as conn:
        keywords = db.due_keywords(conn)
    for kw in keywords:
        try:
            run_keyword_check(settings, kw)
            counts["keywords"] += 1
        except Exception:  # noqa: BLE001
            pass
    with db.db_session(settings) as conn:
        sites = [s for s in db.list_sites(conn) if s.get("monitor_enabled")]
        last_by_site = {}
        for s in sites:
            hist = db.list_index_history(conn, s["id"], limit=1)
            last_by_site[s["id"]] = hist[0]["checked_at"] if hist else None
    cutoff = datetime.now().astimezone() - timedelta(hours=max(1, settings.index_check_interval_hours))
    for site in sites:
        last = last_by_site.get(site["id"])
        if last:
            try:
                if datetime.fromisoformat(last) > cutoff:
                    continue
            except ValueError:
                pass
        for engine in ("google", "baidu"):
            try:
                run_index_check(settings, site, engine)
                counts["index"] += 1
            except Exception:  # noqa: BLE001
                pass
    return counts
