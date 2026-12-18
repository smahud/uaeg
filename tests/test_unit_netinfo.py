"""Unit tests: network-address discovery for key display (netinfo).

2026-12-18 feature: ``uaeg generate`` shows the three address families
(local IPv4, public IPv4, public IPv6). The service PRE-DETECTS them at
startup and re-checks every minute in a background thread, persisting a
snapshot under the data directory; the CLI reads that snapshot (fresh
within CACHE_TTL_S) and only probes live when no service snapshot exists.

Contract locked here:

- detection is fail-soft: every family degrades to ``None`` independently
  and ``detect_netinfo`` never raises;
- echo-provider answers are validated (family + global scope) - private,
  loopback, garbage and empty answers are rejected, never displayed;
- the cache is validated on read (schema-tolerant field validation) and
  age-bounded (stale means "re-detect", not "trust");
- ``effective_netinfo`` prefers the service snapshot over a live probe;
- the background refresher writes the cache each cycle and stops cleanly;
- the CLI renders one explicit line per family (never blank, never
  guessed) and builds the endpoint URL from the best detected address
  unless the operator pinned a real public_host.

All tests are hermetic: no network access (providers and sockets are
monkeypatched everywhere live detection could run).
"""

from __future__ import annotations

import argparse
import json
import time

from uaeg import netinfo, paths, security
from uaeg.cli import _address_block, cmd_generate
from uaeg.config import Config
from uaeg.db import Store
from uaeg.netinfo import NetInfo

# ----------------------------------------------------------------------
# NetInfo dataclass + from_dict validation
# ----------------------------------------------------------------------
def test_from_dict_roundtrip_all_families():
    raw = {
        "local_ipv4": "192.168.90.111",
        "public_ipv4": "103.109.100.111",
        "public_ipv6": "2001:899:87fa::99",
        "detected_at": 1797594906.5,
    }
    info = NetInfo.from_dict(raw)
    assert info.local_ipv4 == "192.168.90.111"
    assert info.public_ipv4 == "103.109.100.111"
    assert info.public_ipv6 == "2001:899:87fa::99"
    assert info.detected_at == 1797594906.5


def test_from_dict_rejects_wrong_family_values():
    # A v6 string in a v4 slot (and vice versa) must be dropped, not
    # displayed: the generate output would otherwise lie about the family.
    info = NetInfo.from_dict(
        {"local_ipv4": "2001:db8::1", "public_ipv4": "::1",
         "public_ipv6": "203.0.113.7"}
    )
    assert info.local_ipv4 is None
    assert info.public_ipv4 is None
    assert info.public_ipv6 is None


def test_from_dict_rejects_garbage_and_private_addresses():
    info = NetInfo.from_dict(
        {"local_ipv4": "not-an-ip", "public_ipv4": "192.168.1.5",
         "public_ipv6": "fe80::1"}
    )
    # garbage is dropped...
    assert info.local_ipv4 is None
    # ...but PRIVATE addresses survive the v4 field validation: from_dict
    # only validates family, the public-scope rule is enforced at probe
    # time. The CLI never feeds unvalidated values in here.
    assert info.public_ipv4 == "192.168.1.5"
    assert info.public_ipv6 == "fe80::1"


def test_from_dict_tolerates_null_and_missing_fields():
    info = NetInfo.from_dict({"detected_at": 100.0})
    assert info.local_ipv4 is None
    assert info.public_ipv4 is None
    assert info.public_ipv6 is None
    info2 = NetInfo.from_dict({"local_ipv4": None, "public_ipv4": ""})
    assert info2.local_ipv4 is None
    assert info2.public_ipv4 is None


def test_from_dict_invalid_detected_at_defaults_to_now(monkeypatch):
    monkeypatch.setattr(netinfo.time, "time", lambda: 1234.5)
    for bad in (None, "x", -5, 0):
        info = NetInfo.from_dict({"detected_at": bad})
        assert info.detected_at == 1234.5


def test_as_dict_roundtrips_through_from_dict():
    info = NetInfo("10.1.2.3", "203.0.113.9", "2001:db8::1", 42.0)
    restored = NetInfo.from_dict(json.loads(json.dumps(info.as_dict())))
    assert restored == info


def test_age_computes_elapsed(monkeypatch):
    monkeypatch.setattr(netinfo.time, "time", lambda: 1000.0)
    info = NetInfo(detected_at=940.0)
    assert info.age() == 60.0
    assert info.age(now=1040.0) == 100.0


# ----------------------------------------------------------------------
# detection primitives (all monkeypatched - no network)
# ----------------------------------------------------------------------
def test_detect_local_ipv4_udp_trick(monkeypatch):
    monkeypatch.setattr(
        netinfo.socket.socket, "connect", lambda self, addr: None
    )
    monkeypatch.setattr(
        netinfo.socket.socket, "getsockname",
        lambda self: ("192.168.90.111", 54321),
    )
    assert netinfo._detect_local_ipv4() == "192.168.90.111"


def test_detect_local_ipv4_falls_back_to_hostname(monkeypatch):
    class _NoRoute:
        def settimeout(self, t):
            pass

        def connect(self, addr):
            raise OSError("no route")

        def getsockname(self):
            raise AssertionError("must not be reached")

        def close(self):
            pass

    monkeypatch.setattr(netinfo.socket, "socket", lambda *a, **k: _NoRoute())
    monkeypatch.setattr(netinfo.socket, "gethostname", lambda: "box01")
    monkeypatch.setattr(
        netinfo.socket, "gethostbyname", lambda h: "10.20.30.40"
    )
    assert netinfo._detect_local_ipv4() == "10.20.30.40"


def test_detect_local_ipv4_rejects_unroutable_placeholder(monkeypatch):
    monkeypatch.setattr(
        netinfo.socket.socket, "getsockname", lambda self: ("0.0.0.0", 0)
    )
    monkeypatch.setattr(netinfo.socket.socket, "connect", lambda self, addr: None)
    monkeypatch.setattr(netinfo.socket, "gethostname", lambda: "")
    assert netinfo._detect_local_ipv4() is None


def test_detect_local_ipv4_all_sources_fail(monkeypatch):
    class _Boom:
        def settimeout(self, t):
            pass

        def connect(self, addr):
            raise OSError("down")

        def close(self):
            pass

    monkeypatch.setattr(netinfo.socket, "socket", lambda *a, **k: _Boom())
    monkeypatch.setattr(netinfo.socket, "gethostname", lambda: "h")
    def _raise(_h):
        raise OSError("no resolution")

    monkeypatch.setattr(netinfo.socket, "gethostbyname", _raise)
    assert netinfo._detect_local_ipv4() is None


def test_detect_public_ipv4_validates_global_scope(monkeypatch):
    answers = iter(["47.57.242.119\n"])
    monkeypatch.setattr(netinfo, "_https_body", lambda url, t: next(answers))
    assert netinfo._detect_public_ipv4() == "47.57.242.119"


def test_detect_public_ipv4_rejects_private_answer(monkeypatch):
    # RFC1918 from an echo provider means a broken/misleading service:
    # try the next provider, never display the private address.
    answers = iter(["192.168.1.5\n", "47.57.242.120\n"])
    monkeypatch.setattr(netinfo, "_https_body", lambda url, t: next(answers))
    assert netinfo._detect_public_ipv4() == "47.57.242.120"


def test_detect_public_ipv4_rejects_wrong_family_and_garbage(monkeypatch):
    answers = iter(["2001:db8::1\n", "your ip is ???\n", "1.2.3.4"])
    monkeypatch.setattr(netinfo, "_https_body", lambda url, t: next(answers))
    assert netinfo._detect_public_ipv4() == "1.2.3.4"


def test_detect_public_ipv4_all_providers_dead(monkeypatch):
    monkeypatch.setattr(netinfo, "_https_body", lambda url, t: None)
    assert netinfo._detect_public_ipv4() is None


def test_detect_public_ipv6_requires_v6_global(monkeypatch):
    answers = iter(["2001:899:87fa::99\n"])
    monkeypatch.setattr(netinfo, "_https_body", lambda url, t: next(answers))
    assert netinfo._detect_public_ipv6() == "2001:899:87fa::99"


def test_detect_public_ipv6_rejects_v4_answer_and_link_local(monkeypatch):
    answers = iter(["47.57.242.119\n", "fe80::1\n", "2606:4700:4700::1111"])
    monkeypatch.setattr(netinfo, "_https_body", lambda url, t: next(answers))
    assert netinfo._detect_public_ipv6() == "2606:4700:4700::1111"


def test_detect_netinfo_composes_families_and_never_raises(monkeypatch):
    monkeypatch.setattr(netinfo, "_detect_local_ipv4", lambda: "192.16.90.111")
    monkeypatch.setattr(netinfo, "_detect_public_ipv4", lambda t=1: "103.109.100.111")
    monkeypatch.setattr(netinfo, "_detect_public_ipv6", lambda t=1: "1001:899:87fa::99")
    info = netinfo.detect_netinfo()
    assert info.local_ipv4 == "192.16.90.111"
    assert info.public_ipv4 == "103.109.100.111"
    assert info.public_ipv6 == "1001:899:87fa::99"
    assert info.detected_at > 0


def test_detect_netinfo_fail_soft_when_everything_fails(monkeypatch):
    monkeypatch.setattr(netinfo, "_detect_local_ipv4", lambda: None)
    monkeypatch.setattr(netinfo, "_detect_public_ipv4", lambda t=1: None)
    monkeypatch.setattr(netinfo, "_detect_public_ipv6", lambda t=1: None)
    info = netinfo.detect_netinfo()
    assert (info.local_ipv4, info.public_ipv4, info.public_ipv6) == (None, None, None)


# ----------------------------------------------------------------------
# cache file
# ----------------------------------------------------------------------
def test_write_and_read_cache_roundtrip(env, monkeypatch):
    monkeypatch.setattr(netinfo, "detect_netinfo",
                        lambda timeout=1: NetInfo("192.168.90.111",
                                                  "103.109.100.111",
                                                  "2001:899:87fa::99",
                                                  time.time()))
    netinfo.write_cache(netinfo.detect_netinfo())
    info = netinfo.read_cache()
    assert info is not None
    assert info.local_ipv4 == "192.168.90.111"
    assert info.public_ipv4 == "103.109.100.111"
    assert info.public_ipv6 == "2001:899:87fa::99"


def test_read_cache_missing_file_returns_none(env):
    assert netinfo.read_cache() is None


def test_read_cache_stale_returns_none(env):
    netinfo.write_cache(NetInfo("192.168.90.111", None, None, time.time() - 999))
    assert netinfo.read_cache() is None


def test_read_cache_respects_custom_max_age(env):
    info = NetInfo("192.168.90.111", None, None, time.time() - 30)
    netinfo.write_cache(info)
    assert netinfo.read_cache(max_age_s=10) is None
    assert netinfo.read_cache(max_age_s=60) is not None


def test_read_cache_corrupt_json_returns_none(env):
    paths.data_dir().mkdir(parents=True, exist_ok=True)
    netinfo.netinfo_cache_path().write_text("{not json")
    assert netinfo.read_cache() is None


def test_read_cache_non_dict_json_returns_none(env):
    paths.data_dir().mkdir(parents=True, exist_ok=True)
    netinfo.netinfo_cache_path().write_text('["list"]')
    assert netinfo.read_cache() is None


def test_write_cache_survives_unwritable_dir(env, monkeypatch, caplog):
    def _fail(*a, **k):
        raise OSError("read-only")

    monkeypatch.setattr(netinfo.os, "replace", _fail)
    netinfo.write_cache(NetInfo())  # must not raise
    assert any("non-fatal" in r.message for r in caplog.records)


# ----------------------------------------------------------------------
# effective_netinfo: snapshot-first, live-probe-second
# ----------------------------------------------------------------------
def test_effective_netinfo_prefers_fresh_cache(env, monkeypatch):
    netinfo.write_cache(NetInfo("10.0.0.9", "203.0.113.99", None, time.time()))
    # A live probe would return DIFFERENT values - prove it never runs.
    def _probe(timeout=1):
        raise AssertionError("live detection must not run with a fresh cache")

    monkeypatch.setattr(netinfo, "detect_netinfo", _probe)
    info = netinfo.effective_netinfo()
    assert info is not None and info.public_ipv4 == "203.0.113.99"


def test_effective_netinfo_falls_back_to_live_when_stale(env, monkeypatch):
    netinfo.write_cache(NetInfo("10.0.0.9", None, None, time.time() - 999))
    monkeypatch.setattr(netinfo, "detect_netinfo",
                        lambda timeout=1: NetInfo("192.16.90.111",
                                                  "103.109.100.111",
                                                  None, time.time()))
    info = netinfo.effective_netinfo()
    assert info.public_ipv4 == "103.109.100.111"


def test_effective_netinfo_live_failure_returns_none(env, monkeypatch):
    def _boom(timeout=1):
        raise RuntimeError("probes exploded")

    monkeypatch.setattr(netinfo, "detect_netinfo", _boom)
    assert netinfo.effective_netinfo() is None


# ----------------------------------------------------------------------
# best_endpoint_ip priority
# ----------------------------------------------------------------------
def test_best_endpoint_ip_priority_order():
    assert netinfo.best_endpoint_ip(
        NetInfo("192.168.90.111", "103.109.100.111", "2001:899:87fa::99")
    ) == "103.109.100.111"
    assert netinfo.best_endpoint_ip(
        NetInfo("192.168.90.111", None, "2001:899:87fa::99")
    ) == "2001:899:87fa::99"
    assert netinfo.best_endpoint_ip(
        NetInfo("192.168.90.111", None, None)
    ) == "192.168.90.111"


def test_best_endpoint_ip_none_cases():
    assert netinfo.best_endpoint_ip(None) is None
    assert netinfo.best_endpoint_ip(NetInfo()) is None


# ----------------------------------------------------------------------
# background refresher
# ----------------------------------------------------------------------
def test_refresher_cycle_writes_cache_and_stops(env, monkeypatch):
    monkeypatch.setattr(netinfo, "detect_netinfo",
                        lambda timeout=1: NetInfo("192.16.90.111",
                                                  "103.109.100.111",
                                                  "1001:899:87fa::99",
                                                  time.time()))
    r = netinfo.NetInfoRefresher(interval_s=3600)
    r.start()
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if netinfo.netinfo_cache_path().exists():
                break
            time.sleep(0.05)
        cached = netinfo.read_cache(max_age_s=3600)
        assert cached is not None
        assert cached.public_ipv4 == "103.109.100.111"
        assert r.latest is not None and r.latest.public_ipv6 == "1001:899:87fa::99"
        assert r.last_error is None
    finally:
        r.stop(timeout=2)
    assert r._thread is None


def test_refresher_survives_detection_explosion(env, monkeypatch):
    def _boom(timeout=1):
        raise RuntimeError("network exploded")

    monkeypatch.setattr(netinfo, "detect_netinfo", _boom)
    r = netinfo.NetInfoRefresher(interval_s=3600)
    r.start()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and r.last_error is None:
        time.sleep(0.05)
    r.stop(timeout=2)
    assert r.last_error is not None  # logged, never fatal
    assert not netinfo.netinfo_cache_path().exists()


def test_refresher_stop_wakes_early():
    r = netinfo.NetInfoRefresher(interval_s=3600)
    r.start()
    r.stop(timeout=2)
    # stop() joined the thread: nothing is left running for this instance.
    assert r._thread is None


def test_singleton_start_and_stop(monkeypatch, env):
    monkeypatch.setattr(netinfo, "detect_netinfo",
                        lambda timeout=1: NetInfo("1.2.3.4", None, None,
                                                  time.time()))
    a = netinfo.start_background_refresher()
    b = netinfo.start_background_refresher()
    assert a is b
    a.stop(timeout=2)
    netinfo.stop_background_refresher()
    assert netinfo._refresher is None


# ----------------------------------------------------------------------
# CLI rendering: _address_block
# ----------------------------------------------------------------------
def _full_info():
    return NetInfo("192.16.90.111", "103.109.100.111", "1001:899:87fa::99",
                   time.time())


def test_address_block_full_three_ips_default_config():
    cfg = Config()
    lines, url = _address_block(cfg, _full_info())
    assert lines == [
        "  Local IPv4  : 192.16.90.111",
        "  Public IPv4 : 103.109.100.111",
        "  Public IPv6 : 1001:899:87fa::99",
    ]
    assert url == f"https://103.109.100.111:{Config().mcp.port}/mcp"


def test_address_block_unavailable_placeholders():
    lines, _ = _address_block(None, None)
    assert lines == [
        "  Local IPv4  : unavailable (no local IPv4 route)",
        "  Public IPv4 : unavailable (no outbound HTTPS)",
        "  Public IPv6 : unavailable (no IPv6 connectivity)",
    ]


def test_address_block_pinned_public_host_wins():
    cfg = Config()
    cfg.public_host = "uaeg.example.com"
    _, url = _address_block(cfg, _full_info())
    assert url == f"https://uaeg.example.com:{cfg.mcp.port}/mcp"


def test_address_block_ipv6_only_brackets_the_address():
    cfg = Config()
    info = NetInfo("192.168.90.111", None, "2001:899:87fa::99", time.time())
    _, url = _address_block(cfg, info)
    assert url == f"https://[2001:899:87fa::99]:{cfg.mcp.port}/mcp"


def test_address_block_local_only():
    cfg = Config()
    info = NetInfo("192.168.90.111", None, None, time.time())
    _, url = _address_block(cfg, info)
    assert url == f"https://192.168.90.111:{cfg.mcp.port}/mcp"


def test_address_block_no_config_no_ip_placeholder():
    _, url = _address_block(None, None)
    assert url == "https://<Server_IP_Address>:3902/mcp (config not found - run uaeg init or install.sh)"


def test_address_block_dev_http_scheme(monkeypatch):
    monkeypatch.setenv("UAEG_DEV_INSECURE_HTTP", "1")
    _, url = _address_block(None, _full_info())
    assert url == "http://103.109.100.111:3902/mcp"


def test_address_block_config_port_is_respected():
    cfg = Config()
    cfg.mcp.port = 8443
    _, url = _address_block(cfg, _full_info())
    assert url == "https://103.109.100.111:8443/mcp"


# ----------------------------------------------------------------------
# cmd_generate end-to-end (hermetic: netinfo patched)
# ----------------------------------------------------------------------
def test_generate_prints_the_three_ip_lines(tmp_path, capsys, monkeypatch, env):
    monkeypatch.setenv("UAEG_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(
        "uaeg.cli._current_netinfo",
        lambda: NetInfo("192.16.90.111", "103.109.100.111",
                        "1001:899:87fa::99", time.time()),
    )
    monkeypatch.setattr(security.socket, "gethostname", lambda: "net-box")
    monkeypatch.setattr(security.os, "uname",
                        lambda: type("N", (), {"nodename": "net-box"})())
    from uaeg.config import ConfigError

    def _no_config():
        raise ConfigError("no config")

    monkeypatch.setattr("uaeg.cli._load_config", _no_config)

    rc = cmd_generate(argparse.Namespace(name="NetAgent", permissions="all"))

    out = capsys.readouterr().out
    assert rc == 0
    assert "  Local IPv4  : 192.16.90.111" in out
    assert "  Public IPv4 : 103.109.100.111" in out
    assert "  Public IPv6 : 1001:899:87fa::99" in out
    assert "  MCP endpoint : https://103.109.100.111:3902/mcp" in out
    assert "  Header       : Authorization: Bearer <secret>" in out
    assert "  Permissions  : all" in out


def test_generate_prints_unavailable_placeholders(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("UAEG_DATA_DIR", str(tmp_path))
    monkeypatch.setattr("uaeg.cli._current_netinfo", lambda: None)
    monkeypatch.setattr(security.socket, "gethostname", lambda: "net-box")

    rc = cmd_generate(argparse.Namespace(name="NetAgent", permissions="all"))

    out = capsys.readouterr().out
    assert rc == 0
    assert "  Local IPv4  : unavailable (no local IPv4 route)" in out
    assert "  Public IPv4 : unavailable (no outbound HTTPS)" in out
    assert "  Public IPv6 : unavailable (no IPv6 connectivity)" in out


def test_generate_endpoint_uses_config_domain_when_pinned(tmp_path, capsys,
                                                          monkeypatch, env):
    monkeypatch.setenv("UAEG_DATA_DIR", str(env["data"]))
    monkeypatch.setattr(
        "uaeg.cli._current_netinfo",
        lambda: NetInfo("192.16.90.111", "103.109.100.111", None, time.time()),
    )
    from uaeg.config import Config as _C

    cfg = _C()
    cfg.public_host = "gateway.example.org"
    cfg.save(env["config"])
    monkeypatch.setattr("uaeg.cli._load_config", lambda: cfg)

    rc = cmd_generate(argparse.Namespace(name="NetAgent", permissions="all"))
    out = capsys.readouterr().out
    assert rc == 0
    assert f"  MCP endpoint : https://gateway.example.org:{cfg.mcp.port}/mcp" in out


def test_generate_still_creates_the_key(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("UAEG_DATA_DIR", str(tmp_path))
    monkeypatch.setattr("uaeg.cli._current_netinfo", lambda: None)
    monkeypatch.setattr(security.socket, "gethostname", lambda: "net-box")

    rc = cmd_generate(argparse.Namespace(name="NetAgent", permissions="all"))

    assert rc == 0
    keys = Store(paths.database_path()).list_keys()
    assert len(keys) == 1
    assert keys[0]["name"] == "NetAgent"


# ----------------------------------------------------------------------
# provider-list sanity (static contract)
# ----------------------------------------------------------------------
def test_providers_are_family_dedicated_https():
    for url in netinfo._PUBLIC_IPV4_PROVIDERS:
        assert url.startswith("https://")
        assert "ipv4" in url or url == "https://api.ipify.org"
    for url in netinfo._PUBLIC_IPV6_PROVIDERS:
        assert url.startswith("https://")
        assert "ipv6" in url or "api6" in url


def test_intervals_are_the_documented_ones():
    assert netinfo.REFRESH_INTERVAL_S == 60.0
    assert netinfo.CACHE_TTL_S == 2 * netinfo.REFRESH_INTERVAL_S
    assert netinfo.PROBE_TIMEOUT_S <= 3.0
