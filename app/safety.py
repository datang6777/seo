from __future__ import annotations

import ipaddress
import socket
import sys
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlparse, urlunparse

from .config import Settings, get_settings

# 本沙箱 / Clash 假 IP 常用网段；不是真实内网目标，但会被 url_safety 判为非公网。
FAKE_IP_NETWORKS = (
    ipaddress.ip_network("198.18.0.0/15"),
)

BLOCKED_HOSTNAMES = {
    "localhost",
    "localhost.localdomain",
    "metadata.google.internal",
    "metadata",
    "metadata.goog",
    "metadata.google.com",
}

# 即使解析到假 IP，也不许加入 LOCAL_TARGETS / 不许审计
INTERNALISH_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".intranet",
    ".corp",
    ".home",
    ".lan",
    ".localdomain",
)


@dataclass
class SafetyResult:
    ok: bool
    normalized_url: str = ""
    host: str = ""
    pinned_ip: str = ""
    reason: str = ""
    uses_fake_ip_dns: bool = False


class _BuiltinUrlSafety:
    """claude-seo 的 url_safety 不存在时的内置兜底实现，校验口径一致：
    只允许解析到公网 IP 的 http(s) 地址。"""

    class URLSafetyError(Exception):
        pass

    @staticmethod
    def is_safe_ip(ip_str: str) -> bool:
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError:
            return False
        return bool(ip.is_global) and not ip.is_multicast

    @classmethod
    def validate_url_strict(cls, url: str):
        parsed = urlparse(url)
        host = parsed.hostname or ""
        try:
            ipaddress.ip_address(host)
            if not cls.is_safe_ip(host):
                raise cls.URLSafetyError(f"不允许访问内网或保留地址：{host}")
            return url, host
        except ValueError:
            pass
        try:
            infos = socket.getaddrinfo(
                host, 443 if parsed.scheme == "https" else 80, type=socket.SOCK_STREAM
            )
        except socket.gaierror as exc:
            raise cls.URLSafetyError(f"无法解析域名：{host}") from exc
        ips = sorted({i[4][0] for i in infos})
        if not ips:
            raise cls.URLSafetyError(f"无法解析域名：{host}")
        for ip in ips:
            if not cls.is_safe_ip(ip):
                raise cls.URLSafetyError(f"域名解析到非公网地址：{ip}")
        return url, ips[0]


def _load_url_safety(settings: Settings):
    scripts = settings.claude_seo_root / "scripts"
    if (scripts / "url_safety.py").exists():
        if str(scripts) not in sys.path:
            sys.path.insert(0, str(scripts))
        try:
            import url_safety  # type: ignore

            return url_safety
        except Exception:
            pass
    return _BuiltinUrlSafety


def _is_fake_ip(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    return any(ip in net for net in FAKE_IP_NETWORKS)


def _blocked_hostname(host: str) -> Optional[str]:
    h = host.lower().rstrip(".")
    if h in BLOCKED_HOSTNAMES:
        return f"禁止访问本机或元数据主机名：{host}"
    for suf in INTERNALISH_SUFFIXES:
        if h.endswith(suf):
            return f"禁止访问内网风格主机名：{host}"
    # 裸主机名且无点，除少见公网情况外多为本机别名；直接拒绝
    if "." not in h:
        return f"禁止访问无点主机名（易指向本机）：{host}"
    return None


def validate_public_http_url(url: str, settings: Optional[Settings] = None) -> SafetyResult:
    """校验用户提交的网址。拒绝非 http(s)、带账号密码、本机/内网/链路本地/元数据。

    假 IP DNS（198.18.0.0/15）仅在「主机名本身不是本机/内网/元数据」时，才允许继续审计，
    并由执行器为该公网主机名设置 CLAUDE_SEO_LOCAL_TARGETS。绝不能把 localhost /
    内网名 / 元数据名因为解析成假 IP 而放行。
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

    # IP 字面量：必须是公网，且不是假 IP
    try:
        ipaddress.ip_address(host)
        if _is_fake_ip(host):
            return SafetyResult(ok=False, reason="不允许直接使用代理假 IP 地址")
        us = _load_url_safety(settings)
        if not us.is_safe_ip(host):
            return SafetyResult(ok=False, reason=f"不允许访问内网或保留地址：{host}")
        # 公网 IP 字面量可以通过
        path = parsed.path or "/"
        normalized = urlunparse((parsed.scheme, parsed.netloc.lower(), path, "", parsed.query, ""))
        return SafetyResult(ok=True, normalized_url=normalized, host=host.lower(), pinned_ip=host)
    except ValueError:
        pass

    path = parsed.path or "/"
    normalized = urlunparse((parsed.scheme, parsed.netloc.lower(), path, "", parsed.query, ""))

    us = _load_url_safety(settings)
    try:
        norm, pinned = us.validate_url_strict(normalized)
        return SafetyResult(ok=True, normalized_url=norm, host=host.lower(), pinned_ip=pinned)
    except us.URLSafetyError as exc:
        msg = str(exc)
        try:
            infos = socket.getaddrinfo(host, 443 if parsed.scheme == "https" else 80, type=socket.SOCK_STREAM)
            ips = sorted({i[4][0] for i in infos})
        except socket.gaierror:
            return SafetyResult(ok=False, reason=f"无法解析域名：{host}")

        # 任一真实内网/链路本地/元数据 IP → 拒绝（即使混有假 IP）
        unsafe = []
        for ip in ips:
            if _is_fake_ip(ip):
                continue
            if not us.is_safe_ip(ip):
                unsafe.append(ip)
        if unsafe:
            return SafetyResult(ok=False, reason=f"域名解析到非公网地址：{', '.join(unsafe)}")

        if ips and all(_is_fake_ip(x) for x in ips):
            # 再次确认主机名本身不可疑（上面已查，这里防守）
            blocked2 = _blocked_hostname(host)
            if blocked2:
                return SafetyResult(ok=False, reason=blocked2)
            return SafetyResult(
                ok=True,
                normalized_url=normalized,
                host=host.lower(),
                pinned_ip=ips[0],
                uses_fake_ip_dns=True,
                reason="本机 DNS 为假 IP，将按任务白名单调用检查脚本",
            )

        return SafetyResult(ok=False, reason=f"地址校验未通过：{msg}")


def local_targets_for(host: str, settings: Optional[Settings] = None) -> str:
    """只把已经通过公网校验的主机名写入 LOCAL_TARGETS。拒绝本机/内网/元数据名。"""
    settings = settings or get_settings()
    parts = []
    for p in (settings.claude_seo_local_targets or "").split(","):
        p = p.strip().lower().rstrip(".")
        if not p:
            continue
        # 配置里若误写了危险名，丢弃
        if _blocked_hostname(p.split(":")[0]):
            continue
        parts.append(p)

    host = (host or "").lower().rstrip(".")
    if host and not _blocked_hostname(host):
        if host not in parts:
            parts.append(host)
        www = f"www.{host}"
        if not host.startswith("www.") and www not in parts and not _blocked_hostname(www):
            parts.append(www)
    return ",".join(parts)


def validate_redirect_url(url: str, settings: Optional[Settings] = None) -> SafetyResult:
    """跳转目标必须重新走同一套校验；失败则不可继续跟随。"""
    return validate_public_http_url(url, settings)
