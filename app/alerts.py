from __future__ import annotations

import json
import logging
from typing import Any, Optional

import requests

from .auditor.compare import issue_key
from .config import Settings

logger = logging.getLogger("seo.alerts")


def send_webhook(settings: Settings, title: str, text: str) -> bool:
    """企业微信/飞书通用 JSON webhook。未配置 URL 时只记日志，不发送。"""
    content = f"{title}\n{text}"
    url = (settings.alert_webhook_url or "").strip()
    if not url:
        logger.info("[alert] %s", content)
        print(f"[alert] {content}", flush=True)
        return False
    # 同时带企业微信（msgtype/text.content）与飞书（msg_type/content.text）字段
    payload = {
        "msgtype": "text",
        "msg_type": "text",
        "text": {"content": content},
        "content": {"text": content},
    }
    try:
        resp = requests.post(url, json=payload, timeout=10)
        ok = resp.status_code < 400
        if not ok:
            logger.warning("[alert] webhook 返回 HTTP %s", resp.status_code)
        return ok
    except Exception as exc:  # noqa: BLE001
        logger.warning("[alert] webhook 发送失败: %s", exc)
        return False


def check_monitor_alert(
    settings: Settings,
    *,
    site: Optional[dict[str, Any]],
    url: str,
    current_score: Optional[int],
    current_findings: list[dict[str, Any]],
    previous_task: Optional[dict[str, Any]],
) -> Optional[str]:
    """巡检完成后判断是否告警：健康分下跌超阈值，或新增 high/critical 问题。"""
    if not previous_task:
        return None
    prev_score = previous_task.get("health_score")
    reasons: list[str] = []
    if (
        prev_score is not None
        and current_score is not None
        and prev_score - current_score >= max(1, settings.alert_score_drop)
    ):
        reasons.append(f"健康分 {prev_score} → {current_score}（下跌 {prev_score - current_score} 分）")
    try:
        prev_findings = json.loads(previous_task.get("findings_json") or "[]")
    except json.JSONDecodeError:
        prev_findings = []
    prev_keys = {issue_key(f) for f in prev_findings if isinstance(f, dict)}
    new_high = [
        f for f in current_findings
        if f.get("severity") in ("critical", "high") and issue_key(f) not in prev_keys
    ]
    if new_high:
        titles = "；".join(str(f.get("title")) for f in new_high[:5])
        reasons.append(f"新增 {len(new_high)} 个高级别问题：{titles}")
    if not reasons:
        return None
    name = (site or {}).get("name") or url
    title = f"【SEO 巡检告警】{name}"
    text = f"站点：{url}\n" + "\n".join(reasons)
    send_webhook(settings, title, text)
    return text
