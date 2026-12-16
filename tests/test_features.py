"""本轮 6 项功能的关键单测：分享 token、排名/收录存储与解析、AI 可见性评分、小工具纯逻辑。"""
from pathlib import Path

import pytest

from app import db
from app.auditor.ai_visibility import (
    collect_html_signals,
    compute_ai_visibility,
    parse_robots_ai_bots,
)
from app.config import Settings
from app.links import extract_links, summarize_outbound
from app.tools import check_meta, generate_robots, keyword_density, parse_robots, parse_sitemap
from app.tracking import find_position, parse_index_count, parse_serp_results


@pytest.fixture()
def conn(tmp_path: Path):
    settings = Settings(data_dir=tmp_path / "data")
    db.init_db(settings)
    connection = db.connect(settings)
    yield connection
    connection.close()


def _site(conn):
    return db.upsert_site(conn, project_code="", name="示例", url="https://example.com/",
                          environment="正式", monitor_enabled=False, monitor_interval_hours=168)


# ---- 分享链接：只存哈希、过期/撤销 ----

def test_share_token_stored_hashed_and_states(conn):
    site = _site(conn)
    task = db.create_task(conn, url=site["url"], normalized_host="example.com",
                          source="manual", site_id=site["id"])
    token, share = db.create_share_link(conn, task_id=task["id"], days=7)
    assert token and token not in share["token_hash"]
    assert share["token_hash"] == db.hash_share_token(token)
    found = db.get_share_by_token(conn, token)
    assert found["id"] == share["id"]
    assert db.share_link_state(found) == "active"
    assert db.get_share_by_token(conn, "wrong-token") is None
    assert db.revoke_share_link(conn, share["id"], task["id"])
    assert db.share_link_state(db.get_share_by_token(conn, token)) == "revoked"
    # 过期
    token2, share2 = db.create_share_link(conn, task_id=task["id"], days=1)
    conn.execute("UPDATE share_links SET expires_at='2000-01-01T00:00:00+08:00' WHERE id=?",
                 (share2["id"],))
    assert db.share_link_state(db.get_share_by_token(conn, token2)) == "expired"


# ---- 排名 / 收录存储 ----

def test_keyword_rank_history_roundtrip(conn):
    site = _site(conn)
    kw = db.add_keyword(conn, site_id=site["id"], keyword="考勤系统", engine="baidu")
    db.record_rank(conn, keyword_row=kw, position=12, found_url="https://example.com/",
                   source="SERP API", status="ok", note="")
    db.record_rank(conn, keyword_row=kw, position=5, found_url="https://example.com/",
                   source="SERP API", status="ok", note="")
    hist = db.list_rank_history(conn, kw["id"])
    assert [h["position"] for h in hist] == [5, 12]
    assert db.previous_rank(conn, kw["id"])["position"] == 5
    listed = db.list_keywords(conn, site["id"])
    assert listed[0]["last_position"] == 5
    # 同站点同词同引擎去重（upsert）
    kw2 = db.add_keyword(conn, site_id=site["id"], keyword="考勤系统", engine="baidu")
    assert kw2["id"] == kw["id"]


def test_index_history_roundtrip(conn):
    site = _site(conn)
    db.record_index_count(conn, site_id=site["id"], engine="google", indexed_count=1000,
                          source="GSC", status="ok", note="")
    db.record_index_count(conn, site_id=site["id"], engine="google", indexed_count=600,
                          source="GSC", status="ok", note="")
    prev = db.previous_index_count(conn, site["id"], "google")
    assert prev["indexed_count"] == 600
    assert len(db.list_index_history(conn, site["id"])) == 2


# ---- SERP / 收录解析 ----

def test_parse_google_serp_and_find_position():
    html = """
    <a href="/url?q=https://other.example.org/a&sa=U"><h3>其他站</h3></a>
    <a href="https://www.example.com/page"><h3>目标页标题文字</h3></a>
    <a href="https://www.google.com/preferences">设置</a>
    """
    results = parse_serp_results(html, "google")
    assert results[0] == "https://other.example.org/a"
    pos, found = find_position(results, "example.com")
    assert pos == 2 and "example.com" in found
    pos2, _ = find_position(results, "notfound.example.net")
    assert pos2 is None


def test_parse_baidu_serp_mu_attribute():
    html = """
    <div class="result c-container" mu="https://example.com/landing">
      <h3><a href="https://www.baidu.com/link?url=abc">标题</a></h3>
    </div>
    <div class="result" mu="https://other.example.org/x">
      <h3><a href="https://www.baidu.com/link?url=def">标题2</a></h3>
    </div>
    """
    results = parse_serp_results(html, "baidu")
    assert results == ["https://example.com/landing", "https://other.example.org/x"]
    assert find_position(results, "example.com")[0] == 1


def test_parse_index_count():
    assert parse_index_count("百度为您找到相关结果约1,234个", "baidu") == 1234
    assert parse_index_count("About 56,700 results (0.42 seconds)", "google") == 56700
    assert parse_index_count("没有数字的结果页", "google") is None


# ---- AI 可见性 ----

def test_parse_robots_ai_bots():
    bots = parse_robots_ai_bots("User-agent: GPTBot\nDisallow: /\n\nUser-agent: *\nAllow: /\n")
    assert bots["GPTBot"] == "blocked"
    assert bots["ClaudeBot"] == "default"
    bots2 = parse_robots_ai_bots("User-agent: *\nDisallow: /\n")
    assert bots2["PerplexityBot"] == "blocked"
    bots3 = parse_robots_ai_bots("User-agent: ClaudeBot\nDisallow: /admin/\n")
    assert bots3["ClaudeBot"] == "partial"


def test_ai_visibility_scoring_good_and_bad():
    good_html = """
    <html><head><title>t</title>
    <meta name="author" content="张三"/>
    <meta property="article:published_time" content="2026-01-01"/>
    <script type="application/ld+json">{"@type":"FAQPage"}</script>
    <script type="application/ld+json">{"@type":"Organization"}</script>
    </head><body><h1>考勤系统是什么？</h1>
    <p>考勤系统是用于记录员工出勤的软件工具，覆盖打卡与审批。</p>
    <ul><li>一</li><li>二</li><li>三</li><li>四</li><li>五</li><li>六</li></ul>
    <p>更多正文内容用于填充词数，让页面不显得过薄，同时给 AI 提供可引用的实质信息与上下文说明文字。</p>
    </body></html>
    """
    raw = {"ai_signals": {"llms_status": 200, "robots_text": "User-agent: *\nAllow: /\n",
                          "html": collect_html_signals(good_html)}}
    result = compute_ai_visibility(raw)
    assert result["score"] is not None and result["score"] >= 80
    assert all(c["status"] in ("pass", "warn") for c in result["checks"])

    bad = compute_ai_visibility({"ai_signals": {
        "llms_status": 404,
        "robots_text": "User-agent: GPTBot\nDisallow: /\nUser-agent: ClaudeBot\nDisallow: /\n",
        "html": collect_html_signals("<html><body><p>hi</p></body></html>"),
    }})
    assert bad["score"] is not None and bad["score"] < 40

    unknown = compute_ai_visibility({})
    assert unknown["score"] is None
    assert all(c["status"] == "unknown" for c in unknown["checks"])


# ---- 外链 / 小工具纯逻辑 ----

def test_outbound_summary():
    pages = [{"url": "https://example.com/", "links": extract_links(
        '<a href="/about">关于</a><a href="https://other.example.org/x" rel="nofollow">外</a>'
        '<a href="https://other.example.org/y">外2</a><a href="https://sub.example.com/z">子域</a>',
        "https://example.com/")}]
    summary = summarize_outbound(pages, "example.com")
    assert summary["outbound_links"] == 2
    assert summary["internal_links"] == 2
    assert summary["nofollow_ratio"] == 0.5
    assert summary["outbound_domains"][0]["host"] == "other.example.org"


def test_tools_pure_logic():
    meta = check_meta("短", "", "https://example.com/")
    assert meta["issues"]
    ok = check_meta("这是一个长度合理的页面标题包含核心关键词信息", "这是一段长度合理的页面描述文字，" * 4)
    assert ok["title_chars"] > 15
    robots = parse_robots("User-agent: *\nDisallow: /admin/\nSitemap: https://example.com/sitemap.xml\n")
    assert robots["sitemaps"] and not robots["issues"]
    generated = generate_robots(sitemap_url="https://example.com/sitemap.xml",
                                disallow_paths="/admin/", block_ai_bots=True)
    assert "GPTBot" in generated and "Sitemap:" in generated
    sitemap = parse_sitemap("<urlset><loc>https://example.com/a</loc><loc>https://example.com/b</loc></urlset>")
    assert sitemap["url_count"] == 2 and not sitemap["is_index"]
    density = keyword_density("考勤系统很好用，考勤系统覆盖打卡审批。" * 3, "考勤系统")
    assert density["count"] == 6 and density["density"] > 0
