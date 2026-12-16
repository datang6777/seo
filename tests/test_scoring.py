from app.auditor.scoring import build_scored_result, extract_findings, score_categories


def _cat(result, name):
    return next(c for c in result["categories"] if c["name"] == name)


def test_unchecked_category_not_scored():
    result = score_categories([], checked_categories={"Technical SEO"})
    assert _cat(result, "Technical SEO")["score"] == 100
    perf = _cat(result, "Performance (CWV)")
    assert perf["score"] is None
    assert perf["checked"] is False
    # 健康分只按已检测类别加权
    assert result["health_score"] == 100
    assert result["checked_weight"] == 22


def test_no_checked_categories_health_zero():
    result = score_categories([], checked_categories=set())
    assert result["health_score"] == 0
    assert all(c["score"] is None for c in result["categories"])


def test_severity_penalty_and_caps():
    findings = [
        {"category": "Technical SEO", "severity": "critical", "title": "x"},
        {"category": "On-Page SEO", "severity": "high", "title": "y"},
        {"category": "Images", "severity": "low", "title": "z"},
    ]
    result = score_categories(findings, checked_categories={"Technical SEO", "On-Page SEO", "Images"})
    assert _cat(result, "Technical SEO")["score"] == 42  # critical 上限
    assert _cat(result, "On-Page SEO")["score"] == 58  # high 上限
    assert _cat(result, "Images")["score"] == 92


def test_finding_implies_checked():
    findings = [{"category": "Images", "severity": "low", "title": "alt"}]
    result = score_categories(findings, checked_categories=set())
    assert _cat(result, "Images")["checked"] is True
    assert _cat(result, "Images")["score"] == 92


def test_extract_hsts_and_www():
    raw = {
        "transport": {
            "headers": {"hsts": {"present": False, "value": None}},
            "redirects": {"www": {"sibling_resolves": True, "same_final_url": False,
                                   "host_final_url": "https://a.com/", "sibling_final_url": "https://www.a.com/"}},
            "findings": [],
        }
    }
    titles = [f["title"] for f in extract_findings(raw)]
    assert any("HSTS" in t for t in titles)
    assert any("www" in t for t in titles)


def test_build_scored_result_quick_raw():
    raw = {
        "url": "https://example.com/",
        "host": "example.com",
        "checked_categories": ["Technical SEO", "On-Page SEO"],
        "transport": {"headers": {"hsts": {"present": True}}, "redirects": {}, "findings": []},
        "page_checks": {"issues": [
            {"id": "missing-title", "title": "缺少页面标题", "severity": "high",
             "evidence": "no title", "recommendation": "加 title", "ok": False},
        ]},
        "limitations": ["快速检查"],
    }
    scored = build_scored_result(raw)
    assert _cat(scored, "Performance (CWV)")["score"] is None
    assert _cat(scored, "On-Page SEO")["score"] == 58
    assert scored["health_score"] > 0
    assert scored["top_findings"]


def test_dedup_findings():
    raw = {
        "transport": {"headers": {"hsts": {"present": False}}, "redirects": {},
                      "findings": [{"id": "hsts-missing"}]},
    }
    findings = extract_findings(raw)
    assert len([f for f in findings if "HSTS" in f["title"]]) == 1
