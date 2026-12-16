from __future__ import annotations

import json
from collections import Counter
from typing import Any

CATEGORY_WEIGHTS = [
    ("Technical SEO", 22),
    ("Content Quality", 23),
    ("On-Page SEO", 20),
    ("Schema / Structured Data", 10),
    ("Performance (CWV)", 10),
    ("AI Search Readiness", 10),
    ("Images", 5),
]

SEVERITY_PENALTY = {
    "critical": 25,
    "high": 15,
    "medium": 8,
    "low": 3,
    "info": 1,
}


def _finding(
    category: str,
    severity: str,
    title: str,
    evidence: str,
    recommendation: str,
) -> dict[str, Any]:
    return {
        "category": category,
        "severity": severity,
        "title": title,
        "evidence": evidence,
        "recommendation": recommendation,
    }


def json_dumps_safe(obj: Any) -> str:
    try:
        return json.dumps(obj, ensure_ascii=False)[:800]
    except TypeError:
        return str(obj)[:800]


def extract_findings(raw: dict[str, Any]) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []

    probe = raw.get("sitemap_probe") or {}
    noindex = int(probe.get("x_robots_noindex") or 0)
    checked = int(probe.get("checked") or 0)
    if noindex > 0:
        sev = "critical" if noindex >= 10 or (checked and noindex / max(checked, 1) > 0.5) else "high"
        samples = probe.get("samples") or []
        sample_txt = "；".join(f"{s.get('url')} => {s.get('x_robots_tag')}" for s in samples[:3])
        findings.append(
            _finding(
                "Technical SEO",
                sev,
                f"站点地图或爬取 URL 中有 {noindex}/{checked} 个响应头带 noindex",
                sample_txt or f"checked={checked}, noindex={noindex}",
                "确认这些 URL 是否有意禁止收录；若无意，移除 X-Robots-Tag noindex，并保证与 meta robots、站点地图一致",
            )
        )

    transport = raw.get("transport") or {}
    text = json_dumps_safe(transport).lower()
    if "hsts" in text and ("missing" in text or "false" in text or "not set" in text or "absent" in text or '"present": false' in text):
        findings.append(
            _finding(
                "Technical SEO",
                "medium",
                "未检测到 HSTS",
                "transport_check 结果中未见有效 Strict-Transport-Security",
                "在确认 HTTP→HTTPS 跳转正常后添加 HSTS",
            )
        )

    crawl = raw.get("crawl") or {}
    pages = crawl.get("pages") if isinstance(crawl, dict) else None
    if isinstance(pages, list) and pages:
        thin = [p for p in pages if isinstance(p, dict) and int(p.get("word_count") or 0) < 80]
        if len(thin) >= max(3, len(pages) // 5):
            avg = sum(int(p.get("word_count") or 0) for p in thin) / max(len(thin), 1)
            findings.append(
                _finding(
                    "Content Quality",
                    "high",
                    f"大量页面正文偏薄（抽样 {len(thin)}/{len(pages)} 页词数偏低）",
                    f"薄页平均词数约 {avg:.0f}，示例：{thin[0].get('url')}",
                    "为关键落地页补充独有、可索引的正文内容，避免模板化短句",
                )
            )
        missing_title = [p for p in pages if isinstance(p, dict) and not (p.get("title") or "").strip()]
        if missing_title:
            findings.append(
                _finding(
                    "On-Page SEO",
                    "high",
                    f"{len(missing_title)} 个页面缺少 title",
                    missing_title[0].get("url") or "",
                    "为每个可索引页面提供唯一、描述性的 title",
                )
            )
        descs = [((p.get("meta_description") or "").strip()) for p in pages if isinstance(p, dict)]
        nonempty = [d for d in descs if d]
        if nonempty:
            c = Counter(nonempty)
            dup = [(k, v) for k, v in c.items() if v >= 5]
            if dup:
                findings.append(
                    _finding(
                        "On-Page SEO",
                        "medium",
                        "多个页面使用高度重复的 meta description",
                        f"最多重复 {dup[0][1]} 次，长度 {len(dup[0][0])}",
                        "按页面主题生成差异化 description，长度建议 120–160 字符",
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
                )
            )
        schema_pages = [p for p in pages if isinstance(p, dict) and (p.get("schema_types") or [])]
        if pages and len(schema_pages) / len(pages) < 0.2:
            findings.append(
                _finding(
                    "Schema / Structured Data",
                    "medium",
                    "多数页面未见结构化数据",
                    f"{len(schema_pages)}/{len(pages)} 页含 schema_types",
                    "在首页与关键模板页补充与业务匹配的 JSON-LD（Organization/WebSite/FAQ 等）",
                )
            )

    host = raw.get("host") or ""
    if host and not host.startswith("www."):
        if "www" in text and "301" not in text:
            findings.append(
                _finding(
                    "Technical SEO",
                    "high",
                    "www 与主域可能未做 301 统一",
                    "transport_check 文本信号；请人工确认 www 是否 301 到主域",
                    "将 www 301 到主域（或反向），并统一 canonical",
                )
            )

    page_checks = raw.get("page_checks") or {}
    issues: list[Any] = []
    if isinstance(page_checks, dict):
        for key in ("issues", "findings", "checks", "failures"):
            val = page_checks.get(key)
            if isinstance(val, list):
                issues = val
                break
        for k, v in page_checks.items():
            if isinstance(v, dict) and v.get("ok") is False:
                issues.append({"id": k, **v})
    for issue in issues[:20]:
        if not isinstance(issue, dict):
            continue
        if issue.get("ok") is True or issue.get("pass") is True:
            continue
        title = str(issue.get("title") or issue.get("id") or issue.get("name") or "页面检查未通过")
        evidence = str(issue.get("evidence") or issue.get("detail") or issue.get("message") or "")[:500]
        severity = str(issue.get("severity") or "medium").lower()
        if severity not in SEVERITY_PENALTY:
            severity = "medium"
        findings.append(
            _finding(
                "On-Page SEO",
                severity,
                title,
                evidence,
                str(issue.get("recommendation") or issue.get("fix") or "按页面检查项修复"),
            )
        )

    cq = raw.get("content_quality") or {}
    if isinstance(cq, dict):
        score = cq.get("overall_quality") or cq.get("score") or cq.get("overall")
        try:
            score_f = float(score)
            if score_f < 60:
                findings.append(
                    _finding(
                        "Content Quality",
                        "medium" if score_f >= 45 else "high",
                        f"首页内容质量分偏低（{score_f:.0f}）",
                        json_dumps_safe({k: cq.get(k) for k in list(cq)[:8]}),
                        "提升首页独特信息量、可读性与主题清晰度",
                    )
                )
        except (TypeError, ValueError):
            pass

    agentic = raw.get("agentic") or {}
    if isinstance(agentic, dict):
        ag_score = agentic.get("score") or agentic.get("overall") or agentic.get("agentic_score")
        try:
            ag_f = float(ag_score)
            if ag_f < 70:
                findings.append(
                    _finding(
                        "AI Search Readiness",
                        "medium",
                        f"Agentic/AI 可访问性得分偏低（{ag_f:.0f}）",
                        json_dumps_safe({k: agentic.get(k) for k in list(agentic)[:8]}),
                        "补充清晰实体信息、FAQ/说明页，确保关键内容在原始 HTML 中可见",
                    )
                )
        except (TypeError, ValueError):
            for k, v in agentic.items():
                if isinstance(v, dict) and v.get("pass") is False:
                    findings.append(
                        _finding(
                            "AI Search Readiness",
                            "medium",
                            f"AI 搜索就绪检查未通过：{k}",
                            str(v)[:400],
                            "按 agentic_check 建议改进页面可被助手理解的信息结构",
                        )
                    )

    lh = raw.get("lighthouse") or {}
    if isinstance(lh, dict) and lh:
        perf = lh.get("performance_score")
        try:
            if perf is not None and float(perf) < 0.7:
                findings.append(
                    _finding(
                        "Performance (CWV)",
                        "high" if float(perf) < 0.5 else "medium",
                        "Lighthouse 移动端性能分偏低",
                        f"性能分={float(perf)*100:.0f}；LCP={lh.get('lcp')}, CLS={lh.get('cls')}, TBT={lh.get('tbt')}",
                        "优化首屏资源、减少布局偏移，改善 LCP/CLS",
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
                        f"LCP={lh.get('lcp')}；numeric LCP={lcp_ms}",
                        "压缩首屏图、使用 fetchpriority、减少阻塞脚本",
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
                        f"CLS 偏高（{cls:.3f}）",
                        "来自本机 Lighthouse 实验室数据",
                        "为图片/广告位预留尺寸，避免首屏弹层引起位移",
                    )
                )
        except (TypeError, ValueError):
            pass

    if not any(f["category"] == "Images" for f in findings):
        findings.append(
            _finding(
                "Images",
                "info",
                "图片检查未发现大面积缺 alt（或样本不足）",
                "基于 crawl_site 汇总",
                "保持内容图有描述性 alt",
            )
        )

    if not any(f["category"] == "AI Search Readiness" for f in findings):
        findings.append(
            _finding(
                "AI Search Readiness",
                "info",
                "未发现明确的 AI 搜索就绪硬伤（或检查数据有限）",
                "基于 agentic_check / 爬取结果",
                "持续补充 FAQ、实体与可引用段落",
            )
        )

    seen = set()
    uniq = []
    for f in findings:
        key = (f["category"], f["title"])
        if key in seen:
            continue
        seen.add(key)
        uniq.append(f)
    return uniq


def score_categories(findings: list[dict[str, Any]]) -> dict[str, Any]:
    by_cat: dict[str, list[dict[str, Any]]] = {name: [] for name, _ in CATEGORY_WEIGHTS}
    for f in findings:
        cat = f.get("category") or "Technical SEO"
        by_cat.setdefault(cat, []).append(f)

    categories = []
    weighted_sum = 0.0
    weight_total = 0
    for name, weight in CATEGORY_WEIGHTS:
        cat_findings = by_cat.get(name) or []
        score = 100
        for f in cat_findings:
            if f.get("severity") == "info":
                continue
            score -= SEVERITY_PENALTY.get(str(f.get("severity")), 5)
        score = max(0, min(100, score))
        if not cat_findings:
            score = 80
        elif all(f.get("severity") == "info" for f in cat_findings):
            score = 85
        categories.append(
            {
                "name": name,
                "score": score,
                "weight": weight,
                "findings": [f for f in cat_findings if f.get("severity") != "info"],
            }
        )
        weighted_sum += score * weight
        weight_total += weight

    health = int(round(weighted_sum / weight_total)) if weight_total else 0
    return {"health_score": health, "categories": categories}


def build_scored_result(raw: dict[str, Any]) -> dict[str, Any]:
    findings = extract_findings(raw)
    scored = score_categories(findings)
    top = sorted(
        [f for f in findings if f.get("severity") in ("critical", "high", "medium")],
        key=lambda x: {"critical": 0, "high": 1, "medium": 2}.get(x["severity"], 9),
    )[:5]
    return {
        "health_score": scored["health_score"],
        "categories": scored["categories"],
        "findings": findings,
        "top_findings": [t["title"] for t in top],
        "limitations": raw.get("limitations") or [],
        "meta": {
            "url": raw.get("url"),
            "host": raw.get("host"),
            "elapsed_sec": raw.get("elapsed_sec"),
            "pages_crawled": ((raw.get("crawl") or {}).get("meta") or {}).get("pages_crawled"),
            "sitemap_probe": raw.get("sitemap_probe"),
            "lighthouse": raw.get("lighthouse"),
            "raw_dir": raw.get("raw_dir"),
        },
    }
