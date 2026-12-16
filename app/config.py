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
