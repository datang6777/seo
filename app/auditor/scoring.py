from __future__ import annotations

import json
from collections import Counter
from typing import Any

SCORING_VERSION = "3"

CATEGORY_WEIGHTS = [
    ("Technical SEO", 22),
    ("Content Quality", 23),
    ("On-Page SEO", 20),
    ("Schema / Structured Data", 10),
    ("Performance (CWV)", 10),
    ("AI Search Readiness", 10),
    ("Images", 5),
]

# 校准到与人工判断同类量级：严重问题会把该类压到中低分，而不是轻微扣分后仍 85+
SEVERITY_PENALTY = {
    "critical": 32,
    "high": 22,
    "medium": 12,
    "low": 8,
    "info": 0,
}


def _finding(
    category: str,
    severity: str,
    title: str,
    evidence: str,
    recommendation: str,
    impact: str = "",
) -> dict[str, Any]:
    return {
        "category": category,
        "severity": severity,
        "title": title,
        "evidence": evidence,
        "impact": impact,
        "recommendation": recommendation,
    }


def _as_dict(obj: Any) -> dict[str, Any]:
    return obj if isinstance(obj, dict) else {}


def extract_findings(raw: dict[str, Any]) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    transport = _as_dict(raw.get("transport"))
    headers = _as_dict(transport.get("headers"))
    hsts = _as_dict(headers.get("hsts"))
    redirects = _as_dict(transport.get("redirects"))
    www = _as_dict(redirects.get("www"))
    transport_findings = transport.get("findings") if isinstance(transport.get("findings"), list) else []

    probe = _as_dict(raw.get("sitemap_probe"))
    noindex = int(probe.get("x_robots_noindex") or 0)
    checked = int(probe.get("checked") or 0)
    samples = probe.get("samples") or []
    if noindex > 0:
        ratio = noindex / max(checked, 1)
        sev = "critical" if noindex >= 10 or ratio >= 0.5 else "high"
        sample_txt = "；".join(
            f"{s.get('url')} => {s.get('x_robots_tag')}" for s in samples[:5] if isinstance(s, dict)
        )
        findings.append(
            _finding(
                "Technical SEO",
                sev,
                f"站点地图或爬取 URL 中有 {noindex}/{checked} 个响应头带 noindex",
                sample_txt or f"checked={checked}, noindex={noindex}",
                "确认这些 URL 是否有意禁止收录；若无意，移除 X-Robots-Tag noindex，并保证与页面 meta robots、站点地图一致",
                impact="搜索引擎按更严格指令处理时，这些 URL 不会被收录；若它们占站点地图大部分，整站可收录页面会极少",
            )
        )
        findings.append(
            _finding(
                "AI Search Readiness",
                "high" if sev == "critical" else "medium",
                "大量页面 noindex，AI 搜索与助手也难以引用这些 URL",
                f"探测 noindex={noindex}/{checked}。AI 抓取通常同样尊重 robots/noindex",
                "先解决 noindex 冲突，再谈 llms.txt / FAQ 等增强项",
                impact="角色页或核心内容若被 noindex，AI 答案与发现路径都会缺这块内容",
            )
        )
        findings.append(
            _finding(
                "On-Page SEO",
                "high",
                "响应头 noindex 可能与页面 meta robots / 站点地图收录意图冲突",
                "若 HTML 写 index,follow 却被 X-Robots-Tag: noindex 覆盖，属于信号冲突",
                "统一响应头、meta robots 与站点地图，只保留一种明确意图",
                impact="冲突时以禁止收录为准，投入的内容与内链无法转化为收录",
            )
        )

    # HSTS：读结构化字段，不依赖截断后的 JSON 字符串
    hsts_missing = hsts.get("present") is False
    if not hsts_missing:
        for item in transport_findings:
            if isinstance(item, dict) and item.get("id") == "hsts-missing":
                hsts_missing = True
                break
    if hsts_missing:
        gaps = hsts.get("preload_gaps") or []
        findings.append(
            _finding(
                "Technical SEO",
                "medium",
                "未检测到 HSTS",
                f"headers.hsts.present={hsts.get('present')!r}；value={hsts.get('value')!r}；gaps={gaps[:3]}",
                "在确认 HTTP→HTTPS 跳转正常后，添加 Strict-Transport-Security（建议含足够 max-age）",
                impact="用户首次或被降级到 HTTP 时缺少强制 HTTPS 保护，也不利于 HSTS 预加载",
            )
        )

    # www 未合并
    www_issue = False
    if www and www.get("sibling_resolves") and www.get("same_final_url") is False:
        www_issue = True
    for item in transport_findings:
        if isinstance(item, dict) and item.get("id") == "www-not-consolidated":
            www_issue = True
            break
    if www_issue:
        findings.append(
            _finding(
                "Technical SEO",
                "high",
                "www 与主域未做 301 统一",
                f"host_final={www.get('host_final_url')}；sibling_final={www.get('sibling_final_url')}；same_final_url={www.get('same_final_url')}",
                "将 www 301 到主域（或反向统一），并保证 canonical 与跳转一致",
                impact="权重与收录信号分散在两套主机名上，还容易出现重复内容",
            )
        )

    crawl = _as_dict(raw.get("crawl"))
    pages = crawl.get("pages") if isinstance(crawl.get("pages"), list) else []
    if pages:
        thin = [p for p in pages if isinstance(p, dict) and int(p.get("word_count") or 0) < 80]
        thin_ratio = len(thin) / max(len(pages), 1)
        if len(thin) >= max(3, len(pages) // 5):
            avg = sum(int(p.get("word_count") or 0) for p in thin) / max(len(thin), 1)
            examples = "；".join(str(p.get("url")) for p in thin[:3])
            sev = "high" if thin_ratio >= 0.4 or avg < 100 else "medium"
            findings.append(
                _finding(
                    "Content Quality",
                    sev,
                    f"大量页面正文偏薄（{len(thin)}/{len(pages)} 页词数偏低）",
                    f"薄页平均词数约 {avg:.0f}。示例：{examples}",
                    "为关键落地页补充独有、可索引的正文（人设、说明、FAQ 等），避免只有短句和导航",
                    impact="薄内容难以获得稳定排名，也难被摘要进搜索结果或 AI 引用",
                )
            )
            if thin_ratio >= 0.5:
                findings.append(
                    _finding(
                        "Content Quality",
                        "medium",
                        "薄内容页面占比过半，站点整体内容厚度不足",
                        f"薄页占比 {thin_ratio:.0%}（{len(thin)}/{len(pages)}）",
                        "按模板批量补齐正文，并抽查渲染后 HTML 是否仍保留主要内容",
                        impact="即使得分项修复技术问题，内容侧仍会拖低整站表现",
                    )
                )

        missing_title = [p for p in pages if isinstance(p, dict) and not (p.get("title") or "").strip()]
        if missing_title:
            findings.append(
                _finding(
                    "On-Page SEO",
                    "high",
                    f"{len(missing_title)} 个页面缺少 title",
                    str(missing_title[0].get("url") or ""),
                    "为每个可索引页面提供唯一、描述性的 title",
                    impact="无 title 的页面在搜索结果中展示差，点击率低",
                )
            )

        descs = [((p.get("meta_description") or "").strip()) for p in pages if isinstance(p, dict)]
        nonempty = [d for d in descs if d]
        if nonempty:
            c = Counter(nonempty)
            dup = [(k, v) for k, v in c.items() if v >= 5]
            if dup:
                # 近似模板：去掉专有名后仍高度相似时，Counter 已能抓住完全相同模板
                findings.append(
                    _finding(
                        "Content Quality",
                        "medium",
                        "多个页面使用高度重复的 meta description",
                        f"最多重复 {dup[0][1]} 次；长度 {len(dup[0][0])}；前 80 字：{dup[0][0][:80]}",
                        "按页面主题生成差异化 description，长度建议 120–160 字符",
                        impact="重复摘要降低点击率，也暴露模板化内容问题",
                    )
                )
            long_desc = [d for d in nonempty if len(d) > 165]
            if len(long_desc) >= 5:
                findings.append(
                    _finding(
                        "On-Page SEO",
                        "medium",
                        f"{len(long_desc)} 个页面 description 过长（>165 字符）",
                        f"示例长度 {len(long_desc[0])}：{long_desc[0][:100]}",
                        "压缩到约 120–160 字符，把重点放在前 120 字符",
                        impact="过长描述在搜索结果中被截断，关键信息可能看不到",
                    )
                )

        missing_alt = sum(int(p.get("images_missing_alt") or 0) for p in pages if isinstance(p, dict))
        if missing_alt >= 5:
            findings.append(
                _finding(
                    "Images",
                    "low",
                    f"爬取页面中累计约 {missing_alt} 张图片缺 alt",
                    "来自 crawl_site 的 images_missing_alt 汇总",
                    "为内容图补充有意义的 alt 文本",
                    impact="图片搜索与无障碍访问受损，次要影响正文页相关性",
                )
            )

        schema_pages = [p for p in pages if isinstance(p, dict) and (p.get("schema_types") or [])]
        if len(schema_pages) / max(len(pages), 1) < 0.2:
            findings.append(
                _finding(
                    "Schema / Structured Data",
                    "medium",
                    "多数页面未见结构化数据",
                    f"{len(schema_pages)}/{len(pages)} 页含 schema_types",
                    "在首页与关键模板页补充与业务匹配的 JSON-LD",
                    impact="缺少富结果与实体提示，搜索理解和展示选项变少",
                )
            )

    # page_checks
    page_checks = _as_dict(raw.get("page_checks"))
    issues: list[Any] = []
    for key in ("issues", "findings", "checks", "failures"):
        val = page_checks.get(key)
        if isinstance(val, list):
            issues = val
            break
    for k, v in page_checks.items():
        if isinstance(v, dict) and v.get("ok") is False:
            issues.append({"id": k, **v})
    for issue in issues[:25]:
        if not isinstance(issue, dict):
            continue
        if issue.get("ok") is True or issue.get("pass") is True:
            continue
        iid = str(issue.get("id") or issue.get("name") or "")
        title = str(issue.get("title") or iid or "页面检查未通过")
        # 稳定标题：去掉易变数值
        if "lazy" in title.lower() or iid == "first-image-lazy-loaded":
            title = "首页首图使用了 lazy 加载"
            cat = "Images"
            sev = "low"
        elif "wide-dom" in title.lower() or "wide-dom" in iid:
            title = "DOM 节点过宽/过多"
            cat = "Performance (CWV)"
            sev = "low"
        else:
            cat = "On-Page SEO"
            sev = str(issue.get("severity") or "medium").lower()
            if sev not in SEVERITY_PENALTY:
                sev = "medium"
        evidence = str(issue.get("evidence") or issue.get("detail") or issue.get("message") or "")[:800]
        findings.append(
            _finding(
                cat,
                sev,
                title,
                evidence,
                str(issue.get("recommendation") or issue.get("fix") or "按页面检查项修复"),
                impact="影响页面体验或抓取效率，通常不是收录阻断项",
            )
        )

    cq = _as_dict(raw.get("content_quality"))
    score = cq.get("overall_quality") or cq.get("score") or cq.get("overall")
    try:
        score_f = float(score)
        if score_f < 60:
            findings.append(
                _finding(
                    "Content Quality",
                    "medium" if score_f >= 45 else "high",
                    "首页内容质量分偏低",
                    f"content_quality 得分={score_f:.0f}；摘要字段={json.dumps({k: cq.get(k) for k in list(cq)[:6]}, ensure_ascii=False)[:500]}",
                    "提升首页独特信息量、可读性与主题清晰度",
                    impact="首页是整站入口，内容弱会削弱品类词与品牌词表现",
                )
            )
    except (TypeError, ValueError):
        pass

    # Agentic / AI readiness：用真实检查项，不用“没问题就给 85”
    agentic = _as_dict(raw.get("agentic"))
    checks = agentic.get("checks") if isinstance(agentic.get("checks"), list) else []
    llms = next((c for c in checks if isinstance(c, dict) and c.get("id") == "llms-txt"), None)
    if llms and str(llms.get("status")) in ("info", "fail", "warn"):
        ev = llms.get("evidence") or {}
        findings.append(
            _finding(
                "AI Search Readiness",
                "medium",
                "未提供可用的 llms.txt（或返回 404）",
                f"status={llms.get('status')}；evidence={json.dumps(ev, ensure_ascii=False)[:400]}",
                "若希望助手更好理解站点，可增加符合约定的 /llms.txt，并保证关键说明页可抓取",
                impact="不是传统搜索硬性因素，但会影响部分 AI 爬虫的站点说明发现",
            )
        )
    content_signal = next((c for c in checks if isinstance(c, dict) and c.get("id") == "content-signal"), None)
    if content_signal and str(content_signal.get("status")) == "info":
        findings.append(
            _finding(
                "AI Search Readiness",
                "low",
                "未声明 Content-Signal 偏好",
                "agentic_check: content-signal 为 info（未声明）",
                "可选：在 robots 分组中声明 search/ai-input/ai-train 偏好",
                impact="仅表达偏好，不替代 noindex/robots 等硬性控制",
            )
        )
    server_rendered = next((c for c in checks if isinstance(c, dict) and c.get("id") == "server-rendered"), None)
    if server_rendered and str(server_rendered.get("status")) == "fail":
        findings.append(
            _finding(
                "AI Search Readiness",
                "high",
                "主要正文依赖 JavaScript，无 JS 时内容不足",
                json.dumps(server_rendered.get("evidence") or {}, ensure_ascii=False)[:500],
                "让关键文案在原始 HTML 中可见，避免纯客户端渲染空壳",
                impact="搜索与多数 AI 抓取看不到正文",
            )
        )

    lh = _as_dict(raw.get("lighthouse"))
    if lh:
        perf = lh.get("performance_score")
        try:
            if perf is not None and float(perf) < 0.7:
                findings.append(
                    _finding(
                        "Performance (CWV)",
                        "high" if float(perf) < 0.5 else "medium",
                        "Lighthouse 移动端性能分偏低",
                        f"性能分={float(perf)*100:.0f}；LCP={lh.get('lcp')}；CLS={lh.get('cls')}；TBT={lh.get('tbt')}",
                        "优化首屏资源、减少布局偏移，改善 LCP/CLS",
                        impact="实验室性能差常与移动端体验和排序信号相关（需结合 CrUX）",
                    )
                )
        except (TypeError, ValueError):
            pass
        try:
            lcp_ms = float(lh.get("lcp_ms") or 0)
            if lcp_ms >= 4000:
                findings.append(
                    _finding(
                        "Performance (CWV)",
                        "high" if lcp_ms >= 8000 else "medium",
                        "LCP 过慢",
                        f"LCP={lh.get('lcp')}；numeric={lcp_ms}",
                        "压缩首屏图、使用 fetchpriority、减少阻塞脚本与弹层干扰",
                        impact="最大内容绘制过慢会显著影响移动端体验",
                    )
                )
        except (TypeError, ValueError):
            pass
        try:
            cls = float(lh.get("cls") or 0)
            if cls >= 0.1:
                findings.append(
                    _finding(
                        "Performance (CWV)",
                        "medium",
                        "CLS 偏高",
                        f"CLS={cls:.3f}（本机 Lighthouse 实验室数据）",
                        "为图片/广告位预留尺寸，避免首屏弹层引起位移",
                        impact="布局偏移造成误点与糟糕体验",
                    )
                )
        except (TypeError, ValueError):
            pass

    # 去重
    seen = set()
    uniq = []
    for f in findings:
        key = (f["category"], f["title"])
        if key in seen:
            continue
        seen.add(key)
        uniq.append(f)
    return uniq


def score_categories(
    findings: list[dict[str, Any]],
    checked_categories: set[str] | None = None,
) -> dict[str, Any]:
    """按类别评分。未检测的类别 score=None、checked=False，不计入加权，
    不再用魔法分冒充检测结果。checked_categories 为 None 时视为全部已检测
    （兼容直接传入 findings 的旧调用）。"""
    by_cat: dict[str, list[dict[str, Any]]] = {name: [] for name, _ in CATEGORY_WEIGHTS}
    for f in findings:
        cat = f.get("category") or "Technical SEO"
        by_cat.setdefault(cat, []).append(f)

    categories = []
    weighted_sum = 0.0
    weight_total = 0
    for name, weight in CATEGORY_WEIGHTS:
        cat_findings = [f for f in (by_cat.get(name) or []) if f.get("severity") != "info"]
        # 有发现必然是检测过的；无发现时看调用方声明的已检测集合
        checked = bool(by_cat.get(name)) or checked_categories is None or name in checked_categories
        if not checked:
            categories.append(
                {"name": name, "score": None, "weight": weight, "checked": False, "findings": []}
            )
            continue
        score = 100
        for f in cat_findings:
            score -= SEVERITY_PENALTY.get(str(f.get("severity")), 8)
        score = max(0, min(100, score))
        sevs = {str(f.get("severity")) for f in cat_findings}
        if "critical" in sevs:
            score = min(score, 42)
        elif "high" in sevs:
            score = min(score, 58)
        elif "medium" in sevs:
            score = min(score, 78)
        categories.append(
            {
                "name": name,
                "score": int(round(score)),
                "weight": weight,
                "checked": True,
                "findings": cat_findings,
            }
        )
        weighted_sum += score * weight
        weight_total += weight

    health = int(round(weighted_sum / weight_total)) if weight_total else 0
    return {"health_score": health, "categories": categories, "checked_weight": weight_total}


def _checked_categories_from_raw(raw: dict[str, Any]) -> set[str]:
    """根据原始结果里实际产出的数据判断哪些类别真正检测过。"""
    explicit = raw.get("checked_categories")
    if isinstance(explicit, (list, set, tuple)):
        return {str(x) for x in explicit}
    checked: set[str] = set()
    if isinstance(raw.get("transport"), dict) and raw.get("transport"):
        checked.add("Technical SEO")
    if isinstance(raw.get("sitemap_probe"), dict) and (raw.get("sitemap_probe") or {}).get("checked"):
        checked.add("Technical SEO")
    crawl = _as_dict(raw.get("crawl"))
    if crawl.get("pages"):
        checked.update({"Content Quality", "On-Page SEO", "Schema / Structured Data", "Images"})
    if isinstance(raw.get("page_checks"), dict) and raw.get("page_checks"):
        checked.update({"On-Page SEO", "Images", "Performance (CWV)"})
    if isinstance(raw.get("content_quality"), dict) and raw.get("content_quality"):
        checked.add("Content Quality")
    if isinstance(raw.get("agentic"), dict) and raw.get("agentic"):
        checked.add("AI Search Readiness")
    if isinstance(raw.get("lighthouse"), dict) and raw.get("lighthouse"):
        checked.add("Performance (CWV)")
    return checked


def build_scored_result(raw: dict[str, Any]) -> dict[str, Any]:
    from .ai_visibility import compute_ai_visibility

    findings = extract_findings(raw)
    scored = score_categories(findings, _checked_categories_from_raw(raw))
    top = sorted(
        [f for f in findings if f.get("severity") in ("critical", "high", "medium")],
        key=lambda x: {"critical": 0, "high": 1, "medium": 2}.get(str(x.get("severity")), 9),
    )[:5]
    conclusion = ""
    if top:
        conclusion = top[0].get("title") or ""
    return {
        "health_score": scored["health_score"],
        "categories": scored["categories"],
        "findings": findings,
        "top_findings": [t["title"] for t in top],
        "conclusion": conclusion,
        "limitations": raw.get("limitations") or [],
        "ai_visibility": compute_ai_visibility(raw),
        "checked_weight": scored.get("checked_weight"),
        "meta": {
            "url": raw.get("url"),
            "host": raw.get("host"),
            "elapsed_sec": raw.get("elapsed_sec"),
            "pages_crawled": (_as_dict(_as_dict(raw.get("crawl")).get("meta")).get("pages_crawled")),
            "sitemap_probe": raw.get("sitemap_probe"),
            "lighthouse": raw.get("lighthouse"),
            "transport_hsts_present": _as_dict(_as_dict(_as_dict(raw.get("transport")).get("headers")).get("hsts")).get("present"),
            "raw_dir": raw.get("raw_dir"),
        },
    }
