from __future__ import annotations

import ipaddress
import socket
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse, urlunparse

from .config import Settings, get_settings

# 本沙箱 / Clash 假 IP 常用网段；不是真实内网目标，但会被 url_safety 判为非公网。
FAKE_IP_NETWORKS = (
    ipaddress.ip_network("198.18.0.0/15"),
)


@dataclass
class SafetyResult:
    ok: bool
    normalized_url: str = ""
    host: str = ""
    pinned_ip: str = ""
    reason: str = ""
    uses_fake_ip_dns: bool = False


def _load_url_safety(settings: Settings):
    scripts = str(settings.claude_seo_root / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import url_safety  # type: ignore

    return url_safety


def _is_fake_ip(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    return any(ip in net for net in FAKE_IP_NETWORKS)


def _blocked_hostname(host: str) -> Optional[str]:
    h = host.lower().rstrip(".")
    blocked = {
        "localhost",
        "localhost.localdomain",
        "metadata.google.internal",
        "metadata",
        "metadata.goog",
    }
    if h in blocked or h.endswith(".localhost"):
        return f"禁止访问本机或元数据主机名：{host}"
    return None


def validate_public_http_url(url: str, settings: Optional[Settings] = None) -> SafetyResult:
    """校验用户提交的网址。拒绝非 http(s)、带账号密码、本机/内网/链路本地/元数据。

    本机若使用 198.18.x 假 IP DNS，在排除真实危险地址后允许继续，并由执行器
    为该任务设置 CLAUDE_SEO_LOCAL_TARGETS（与 2026-12-14 审计相同做法）。
    """
    settings = settings or get_settings()
    raw = (url or "").strip()
    if not raw:
        return SafetyResult(ok=False, reason="请填写网址")

    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https"):
        return SafetyResult(ok=False, reason="只允许 http 或 https 网址")
    if parsed.username or parsed.password:
        return SafetyResult(ok=False, reason="不允许带用户名或密码的网址")
    if not parsed.hostname:
        return SafetyResult(ok=False, reason="网址缺少主机名")

    host = parsed.hostname
    blocked = _blocked_hostname(host)
    if blocked:
        return SafetyResult(ok=False, reason=blocked)

    # IP 字面量：必须是公网，且不是假 IP（假 IP 字面量无意义）
    try:
        ip = ipaddress.ip_address(host)
        if _is_fake_ip(host):
            return SafetyResult(ok=False, reason="不允许直接使用代理假 IP 地址")
        us = _load_url_safety(settings)
        if not us.is_safe_ip(host):
            return SafetyResult(ok=False, reason=f"不允许访问内网或保留地址：{host}")
    except ValueError:
        ip = None

    # 组装规范化 URL（去掉 fragment）
    path = parsed.path or "/"
    normalized = urlunparse((parsed.scheme, parsed.netloc.lower(), path, "", parsed.query, ""))

    us = _load_url_safety(settings)
    try:
        norm, pinned = us.validate_url_strict(normalized)
        return SafetyResult(ok=True, normalized_url=norm, host=host.lower(), pinned_ip=pinned)
    except us.URLSafetyError as exc:
        msg = str(exc)
        # 假 IP DNS 环境：解析结果全是 198.18.x 时，对「看起来像公网站点」放行
        try:
            infos = socket.getaddrinfo(host, 443 if parsed.scheme == "https" else 80, type=socket.SOCK_STREAM)
            ips = sorted({i[4][0] for i in infos})
        except socket.gaierror:
            return SafetyResult(ok=False, reason=f"无法解析域名：{host}")

        if ips and all(_is_fake_ip(x) for x in ips):
            # 再确认不是被硬拦截的主机名（上面已查）
            return SafetyResult(
                ok=True,
                normalized_url=normalized,
                host=host.lower(),
                pinned_ip=ips[0],
                uses_fake_ip_dns=True,
                reason="本机 DNS 为假 IP，将按任务白名单调用检查脚本",
            )

        # 真实内网解析
        return SafetyResult(ok=False, reason=f"地址校验未通过：{msg}")


def local_targets_for(host: str, settings: Optional[Settings] = None) -> str:
    settings = settings or get_settings()
    parts = [p.strip() for p in (settings.claude_seo_local_targets or "").split(",") if p.strip()]
    host = host.lower().rstrip(".")
    if host and host not in parts:
        parts.append(host)
    www = f"www.{host}"
    if host and not host.startswith("www.") and www not in parts:
        parts.append(www)
    return ",".join(parts)
