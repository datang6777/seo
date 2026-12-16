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
