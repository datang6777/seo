import socket

import pytest

from app.config import Settings
from app.safety import local_targets_for, validate_public_http_url, validate_redirect_url


@pytest.fixture()
def settings(tmp_path):
    return Settings(
        data_dir=tmp_path,
        claude_seo_root=tmp_path / "no-claude-seo",
        _env_file=None,
    )


@pytest.mark.parametrize(
    "url",
    [
        "",
        "ftp://example.com/",
        "example.com",
        "https://user:pass@example.com/",
        "https://localhost/",
        "https://foo.localhost/",
        "https://db.internal/",
        "https://metadata.google.internal/",
        "https://intranet/",
        "http://127.0.0.1/",
        "http://10.0.0.5/",
        "http://192.168.1.1/",
        "http://169.254.169.254/",
        "http://198.18.0.10/",
        "http://[::1]/",
    ],
)
def test_blocked_urls(settings, url):
    result = validate_public_http_url(url, settings)
    assert not result.ok, url
    assert result.reason


def test_public_ip_literal_ok(settings):
    result = validate_public_http_url("https://8.8.8.8/path?q=1", settings)
    assert result.ok
    assert result.host == "8.8.8.8"
    assert result.pinned_ip == "8.8.8.8"


def _fake_getaddrinfo(ip):
    def fake(host, port, type=0, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

    return fake


def test_public_domain_ok(settings, monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo("93.184.216.34"))
    result = validate_public_http_url("https://example.com/", settings)
    assert result.ok
    assert result.host == "example.com"
    assert result.pinned_ip == "93.184.216.34"


def test_domain_resolving_to_private_blocked(settings, monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo("10.1.2.3"))
    result = validate_public_http_url("https://evil.example.com/", settings)
    assert not result.ok


def test_domain_fake_ip_dns_allowed_with_flag(settings, monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo("198.18.1.2"))
    result = validate_public_http_url("https://example.com/", settings)
    assert result.ok
    assert result.uses_fake_ip_dns


def test_unresolvable_domain_blocked(settings, monkeypatch):
    def boom(*args, **kwargs):
        raise socket.gaierror("nope")

    monkeypatch.setattr(socket, "getaddrinfo", boom)
    result = validate_public_http_url("https://nope.example.com/", settings)
    assert not result.ok


def test_redirect_uses_same_validation(settings):
    assert not validate_redirect_url("http://127.0.0.1/admin", settings).ok
    assert validate_redirect_url("https://8.8.8.8/", settings).ok


def test_local_targets_filters_dangerous_names(settings):
    settings.claude_seo_local_targets = "localhost,example.com,db.internal"
    targets = local_targets_for("example.com", settings)
    assert "localhost" not in targets
    assert "db.internal" not in targets
    assert "example.com" in targets
    assert "www.example.com" in targets


def test_local_targets_rejects_internal_host(settings):
    assert local_targets_for("localhost", settings) == ""
