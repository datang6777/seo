from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parents[1]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(ROOT / "config.env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    host: str = "127.0.0.1"
    port: int = 8765
    data_dir: Path = ROOT / "data"
    claude_seo_root: Path = Path("/workspace/seo-audit/claude-seo")
    claude_seo_python: Path = Path("/workspace/seo-audit/venv/bin/python")
    lighthouse_bin: Path = Path("/workspace/seo-audit/tools/node_modules/.bin/lighthouse")
    chrome_path: Path = Path("/usr/bin/google-chrome")
    report_llm_key: str = Field(default="", repr=False)
    report_llm_model: str = ""
    queue_limit: int = 20
    task_timeout_sec: int = 1800
    heartbeat_timeout_sec: int = 1200
    max_pages: int = 100
    max_sitemap_probe: int = 220
    scheduler_tick_sec: int = 30
    claude_seo_local_targets: str = ""
    # worker 并发数（同时执行的审计任务数）
    worker_concurrency: int = 2
    # 结果缓存：同一网址+模式在此小时数内复用上次完成结果；0 表示关闭
    result_cache_hours: float = 6
    # 巡检告警 webhook（企业微信/飞书通用 JSON）；留空只记录日志不发送
    alert_webhook_url: str = Field(default="", repr=False)
    # 巡检健康分下跌达到该分数触发告警
    alert_score_drop: int = 5
    # 注册邀请码；留空则开放注册（兼容旧部署）
    register_invite_code: str = Field(default="", repr=False)
    # 登录限速：窗口内失败达到次数后锁定
    login_max_failures: int = 5
    login_lock_minutes: int = 15
    # ---- 关键词排名跟踪 ----
    # SERP API 接入点：endpoint 支持 {keyword}/{engine}/{domain} 占位符，
    # 期望返回 JSON：{"position": 3, "url": "https://..."} 或 {"results": [{"url": ...}, ...]}
    serp_api_endpoint: str = ""
    serp_api_key: str = Field(default="", repr=False)
    # 公开搜索结果页尽力抓取（不稳定、可能被搜索引擎拦截）；默认关闭，需显式开启
    serp_scrape_enabled: bool = False
    rank_check_interval_hours: int = 24
    # 排名下跌达到该名次触发 webhook 告警
    rank_alert_drop: int = 5
    # ---- 收录监控 ----
    # 百度搜索资源平台 token（预留接入点；百度无公开收录量查询 API，配了也仅作标注）
    baidu_zz_token: str = Field(default="", repr=False)
    # Google Search Console OAuth access token + 站点属性（sc-domain:example.com 或 https://example.com/）
    gsc_access_token: str = Field(default="", repr=False)
    gsc_site_url: str = ""
    # site: 查询尽力抓取估算收录量（不稳定）；默认关闭，需显式开启
    index_scrape_enabled: bool = False
    index_check_interval_hours: int = 24
    # 收录量骤降比例阈值（0.3 = 跌超 30% 告警）
    index_alert_drop_ratio: float = 0.3
    # ---- 外链分析 ----
    # Common Crawl 索引尽力查询（免费公开索引；失败自动降级标注）
    common_crawl_enabled: bool = True
    link_sample_pages: int = 5
    link_dead_check_limit: int = 30
    # ---- 报告分享 ----
    share_default_days: int = 7
    # ---- 小工具 ----
    tool_link_limit: int = 50

    @property
    def db_path(self) -> Path:
        return self.data_dir / "seo_site.sqlite3"

    @property
    def reports_dir(self) -> Path:
        return self.data_dir / "reports"

    @property
    def raw_dir(self) -> Path:
        return self.data_dir / "raw"

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.reports_dir.mkdir(parents=True, exist_ok=True)
        self.raw_dir.mkdir(parents=True, exist_ok=True)


@lru_cache
def get_settings() -> Settings:
    s = Settings()
    s.ensure_dirs()
    return s


def mask_secret(value: str) -> str:
    if not value:
        return ""
    return "***"
