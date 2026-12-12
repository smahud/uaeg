"""A1 (enterprise program 2026-12-13): health-check URL single source of truth.

``uaeg status`` and ``uaeg doctor`` used to construct
``https://{host}:{port}/healthz`` inline. That construction:

- produced an INVALID URL for IPv6 literal binds (``https://2001:db8::1:3902/...``
  - the address is not bracketed),
- ignored the explicit UAEG_DEV_INSECURE_HTTP=1 development escape hatch, so
  a healthy HTTP listener was reported as ``health: unreachable`` (false
  negative), and
- existed in TWO places with no shared helper.

The contract is now locked here: ``Config.health_probe_host()`` (concrete
probe address, wildcard-aware) and ``Config.health_url()`` (scheme, host,
port, path - the ONLY place a /healthz URL is ever assembled), plus the
plumbing proof that status/doctor actually pass that URL to the probe.
"""

from __future__ import annotations

import json

import pytest

from conftest import write_test_config
from uaeg.config import Config
from uaeg.tlsutil import classify_host


def _cfg(**mcp) -> Config:
    cfg = Config()
    for key, value in mcp.items():
        setattr(cfg.mcp, key, value)
    return cfg


# ----------------------------------------------------------------------
# health_probe_host: concrete probe address for every bind type
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    "bind,expected",
    [
        ("127.0.0.1", "127.0.0.1"),          # IPv4 loopback
        ("192.0.2.10", "192.0.2.10"),        # IPv4 LAN literal
        ("2001:db8::1", "2001:db8::1"),       # IPv6 literal (kept concrete)
        ("::1", "::1"),                       # IPv6 loopback
        ("gw.example.com", "gw.example.com"), # DNS name
        ("0.0.0.0", "127.0.0.1"),             # IPv4 wildcard -> IPv4 loopback
        ("::", "::1"),                        # IPv6 wildcard -> IPv6 loopback
        ("*", "127.0.0.1"),                   # symbolic wildcard
        ("", "127.0.0.1"),                    # defensive: empty bind
    ],
)
def test_health_probe_host_per_bind_type(bind, expected):
    assert _cfg(bind=bind).health_probe_host() == expected


def test_health_probe_host_for_ipv6_wildcard_is_ipv6_loopback():
    # An IPv6-only host has no working 127.0.0.1; the :: wildcard socket
    # accepts ::1 loopback connections (dual-stack binds included).
    probe = _cfg(bind="::").health_probe_host()
    assert classify_host(probe) == "ipv6"


# ----------------------------------------------------------------------
# health_url: the single construction site (host matrix x TLS mode)
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    "bind,host_in_url",
    [
        ("127.0.0.1", "127.0.0.1"),
        ("192.0.2.10", "192.0.2.10"),
        ("2001:db8::1", "[2001:db8::1]"),       # IPv6 literal MUST be bracketed
        ("::1", "[::1]"),
        ("gw.example.com", "gw.example.com"),
        ("0.0.0.0", "127.0.0.1"),               # wildcard -> loopback probe
        ("::", "[::1]"),
        ("*", "127.0.0.1"),
    ],
)
def test_health_url_https_for_every_host_type(bind, host_in_url):
    url = _cfg(bind=bind, port=3902).health_url()
    assert url == f"https://{host_in_url}:3902/healthz"


def test_health_url_uses_the_effective_configured_port():
    assert _cfg(port=3952).health_url() == "https://127.0.0.1:3952/healthz"


def test_health_url_https_by_default_never_plain_http():
    # No insecure TLS bypass in production: without the explicit escape
    # hatch the scheme is https even for loopback binds.
    import os

    os.environ.pop("UAEG_DEV_INSECURE_HTTP", None)
    assert _cfg(bind="127.0.0.1").health_url().startswith("https://")


def test_health_url_dev_http_escape_hatch_is_respected(monkeypatch):
    # The development-only mode the SERVER actually serves must also be the
    # mode the diagnostics probe (previously: hardcoded https -> the doctor
    # reported a healthy HTTP listener as unreachable).
    monkeypatch.setenv("UAEG_DEV_INSECURE_HTTP", "1")
    assert _cfg(bind="127.0.0.1", port=3902).health_url() == \
        "http://127.0.0.1:3902/healthz"
    monkeypatch.setenv("UAEG_DEV_INSECURE_HTTP", "1")
    assert _cfg(bind="2001:db8::1").health_url() == "http://[2001:db8::1]:3902/healthz"


def test_health_url_dev_escape_hatch_is_not_sticky(monkeypatch):
    monkeypatch.delenv("UAEG_DEV_INSECURE_HTTP", raising=False)
    assert _cfg(bind="127.0.0.1").health_url().startswith("https://")


def test_health_url_explicit_host_override():
    cfg = _cfg(bind="0.0.0.0", port=3902)
    assert cfg.health_url("10.0.0.5") == "https://10.0.0.5:3902/healthz"
    assert cfg.health_url("2001:db8::7") == "https://[2001:db8::7]:3902/healthz"


# ----------------------------------------------------------------------
# Plumbing: status/doctor pass the shared URL to the probe (no inline
# construction anywhere else)
# ----------------------------------------------------------------------
def test_status_probes_with_the_shared_health_url(env, monkeypatch):
    import uaeg.cli as cli

    write_test_config(env, mcp_port=3952)
    seen: dict[str, str] = {}

    def fake_get(url, **kwargs):
        seen["url"] = url
        return {"status": "ok", "version": "test", "uptime_seconds": 1}

    monkeypatch.setattr(cli, "_http_get_json", fake_get)
    monkeypatch.setattr(cli, "_port_listening", lambda host, port: True)
    monkeypatch.setattr(cli, "_service_state", lambda: "active")

    cfg = Config.load()
    rc = cli.main(["status"])
    assert rc == 0
    assert seen["url"] == cfg.health_url()
    assert seen["url"].startswith("https://")
    assert ":3952/healthz" in seen["url"]


def test_doctor_probes_with_the_shared_health_url(env, monkeypatch):
    import uaeg.cli as cli

    write_test_config(env, mcp_port=3953)
    seen: dict[str, str] = {}

    def fake_get(url, **kwargs):
        seen["url"] = url
        return {"status": "ok", "version": "test", "uptime_seconds": 1}

    monkeypatch.setattr(cli, "_http_get_json", fake_get)
    monkeypatch.setattr(cli, "_port_listening", lambda host, port: True)
    monkeypatch.setattr(cli, "_service_state", lambda: "active")
    # Keep the TLS-certificate checks deterministic: no self-signed material
    # is provisioned in this env, so the check reports the actionable
    # missing-file failure - that is fine, the health URL is what is locked.
    monkeypatch.setattr(cli, "_detect_init_system", lambda: "none")

    cfg = Config.load()
    rc = cli.main(["doctor"])
    assert rc == 1  # TLS file missing => doctor reports failures, that is fine
    assert seen["url"] == cfg.health_url()


def test_status_under_dev_http_mode_reports_health_ok(env, monkeypatch):
    # The actual A1 defect: with UAEG_DEV_INSECURE_HTTP=1 the listener
    # serves plain HTTP; status must not report it as unreachable.
    import uaeg.cli as cli

    write_test_config(env, mcp_port=3954)
    seen: dict[str, dict] = {}

    def fake_get(url, **kwargs):
        seen["url"] = url
        return {"status": "ok", "version": "test", "uptime_seconds": 2}

    monkeypatch.setenv("UAEG_DEV_INSECURE_HTTP", "1")
    monkeypatch.setattr(cli, "_http_get_json", fake_get)
    monkeypatch.setattr(cli, "_port_listening", lambda host, port: True)
    monkeypatch.setattr(cli, "_service_state", lambda: "active")

    rc = cli.main(["status"])
    assert rc == 0
    assert seen["url"].startswith("http://")
    assert "unreachable" not in json.dumps(seen)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-v"]))
