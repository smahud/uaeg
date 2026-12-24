"""Network address discovery for UAEG (server-side + CLI-shared).

``uaeg generate`` shows the operator THREE address families for the same
box so the key can be pointed at the right listener immediately:

- Local IPv4  - the address of the interface UAEG is deployed on (LAN
                clients, VPN clients, docker networks).
- Public IPv4 - the address the Internet sees (the VPS main address for
                most providers; the edge-router address on NAT'd hosts).
- Public IPv6 - when the host has global IPv6 connectivity at all.

Detection is deliberately CHEAP and FAIL-SOFT:

- Local IPv4 uses the UDP ``connect`` trick (the OS picks the route to a
  public resolver and reports the interface address - no packet is ever
  sent), falling back to resolving the hostname.
- Public addresses come from HTTPS echo endpoints dedicated to one family
  (A-only / AAAA-only hostnames), so a dual-stack host can never be
  mistaken about which family it learned. Each probe has a short timeout
  and every value is validated with ``ipaddress`` (global-scope only) -
  a provider misbehaving yields ``None``, never garbage.
- When the UAEG service runs it PRE-DETECTS the addresses at startup and
  a background thread re-checks every minute, persisting a small JSON
  snapshot under the data directory. ``uaeg generate`` then reads that
  snapshot (fresh within ``CACHE_TTL_S``) instead of probing the network
  itself; a live one-shot detection only runs when no service snapshot is
  available (service down, first run, or a stale cache).
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import socket
import threading
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import paths

log = logging.getLogger("uaeg.netinfo")

#: Refresh cadence of the background re-check thread while the service
#: runs (operator request: re-detect every minute). Also the freshness
#: budget family for the cache read.
REFRESH_INTERVAL_S = 60.0

#: How old the persisted snapshot may be before ``uaeg generate``
#: considers it stale and re-detects live (2 refresh periods: one
#: re-check may legitimately fail or race without degrading the CLI).
CACHE_TTL_S = 2.0 * REFRESH_INTERVAL_S

#: Per-HTTPS-probe timeout. Short on purpose: an offline host must not
#: hang ``uaeg generate``; providers answer in well under a second.
PROBE_TIMEOUT_S = 3.0

#: Family-dedicated echo providers, tried in order until one returns a
#  valid global address of the REQUESTED family. A-only and AAAA-only
#  hostnames make the family of the answer unambiguous.
_PUBLIC_IPV4_PROVIDERS = (
    "https://ipv4.icanhazip.com",
    "https://api.ipify.org",
    "https://ipv4.seeip.org",
)
_PUBLIC_IPV6_PROVIDERS = (
    "https://ipv6.icanhazip.com",
    "https://api6.ipify.org",
    "https://ipv6.seeip.org",
)

#: Route-breaking target for the UDP local-address trick. Any public
#: address works equally; none is preferred over another and NO packet
#: is transmitted (UDP connect only fills in the local endpoint).
_UDP_ROUTE_TARGET = ("192.0.2.1", 80)


@dataclass
class NetInfo:
    """One network-address snapshot for this host."""

    local_ipv4: str | None = None
    public_ipv4: str | None = None
    public_ipv6: str | None = None
    detected_at: float = field(default_factory=time.time)

    def as_dict(self) -> dict[str, object]:
        d = asdict(self)
        d["schema"] = "uaeg-netinfo-v1"
        return d

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> "NetInfo":
        def _opt_ip(key: str) -> str | None:
            value = data.get(key)
            if not isinstance(value, str) or not value:
                return None
            try:
                if ipaddress.ip_address(value).version != 4:
                    return None
            except ValueError:
                return None
            return value

        def _opt_ip6(key: str) -> str | None:
            value = data.get(key)
            if not isinstance(value, str) or not value:
                return None
            try:
                if ipaddress.ip_address(value).version != 6:
                    return None
            except ValueError:
                return None
            return value

        detected_at = data.get("detected_at")
        if not isinstance(detected_at, (int, float)) or detected_at <= 0:
            detected_at = time.time()
        return cls(
            local_ipv4=_opt_ip("local_ipv4"),
            public_ipv4=_opt_ip("public_ipv4"),
            public_ipv6=_opt_ip6("public_ipv6"),
            detected_at=float(detected_at),
        )

    def age(self, now: float | None = None) -> float:
        return (time.time() if now is None else now) - self.detected_at


# ----------------------------------------------------------------------
# cache file
# ----------------------------------------------------------------------
def netinfo_cache_path() -> Path:
    return paths.data_dir() / "netinfo.json"


def write_cache(info: NetInfo) -> Path:
    """Persist the snapshot atomically (tmp file + rename).

    Failures are logged, never raised: the cache is an optimization, not
    a promise - ``uaeg generate`` falls back to live detection.
    """
    path = netinfo_cache_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(info.as_dict(), sort_keys=True) + "\n")
        os.replace(tmp, path)
    except OSError as exc:
        log.warning("netinfo cache write failed (non-fatal): %s", exc)
    return path


def read_cache(max_age_s: float = CACHE_TTL_S) -> NetInfo | None:
    """Fresh, valid snapshot or ``None`` (missing/stale/corrupt)."""
    path = netinfo_cache_path()
    try:
        raw = json.loads(path.read_text())
        if not isinstance(raw, dict):
            return None
        info = NetInfo.from_dict(raw)
    except (OSError, ValueError):
        return None
    # A future stamp (clock stepped back) must not look fresh forever.
    if not -max_age_s <= info.age() <= max_age_s:
        return None
    return info


# ----------------------------------------------------------------------
# detection primitives
# ----------------------------------------------------------------------
def _detect_local_ipv4() -> str | None:
    """The IPv4 address of the interface that reaches the Internet.

    UDP connect trick first (no packet leaves the host); hostname
    resolution second; ``None`` when the host has no usable IPv4 at all.
    Only validated IPv4 values are returned - ``0.0.0.0`` (no route
    chosen) and non-IP garbage are rejected.
    """
    candidates: list[str] = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.settimeout(2.0)
            s.connect(_UDP_ROUTE_TARGET)
            candidates.append(s.getsockname()[0])
        finally:
            s.close()
    except OSError:
        pass
    try:
        host = socket.gethostname()
        if host:
            candidates.append(socket.gethostbyname(host))
    except OSError:
        pass
    for value in candidates:
        try:
            parsed = ipaddress.ip_address(value)
        except ValueError:
            continue
        # 0.0.0.0 means "the OS never chose a route" (or an empty local
        # endpoint) - displaying it would be a lie, not an address.
        if parsed.version == 4 and not parsed.is_unspecified:
            return str(parsed)
    return None


def _https_body(url: str, timeout: float) -> str | None:
    """GET an echo endpoint and return its text body (stripped).

    Bounded, exception-free: any failure maps to ``None`` so the caller
    can try the next provider.
    """
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "uaeg-netinfo"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read(64)
        return data.decode("utf-8", "replace").strip()
    except (OSError, ValueError, urllib.error.URLError):
        return None


def _detect_public_ipv4(timeout: float = PROBE_TIMEOUT_S) -> str | None:
    for provider in _PUBLIC_IPV4_PROVIDERS:
        body = _https_body(provider, timeout)
        if not body:
            continue
        for token in body.split():
            try:
                parsed = ipaddress.ip_address(token)
            except ValueError:
                continue
            if parsed.version == 4 and parsed.is_global:
                return str(parsed)
    return None


def _detect_public_ipv6(timeout: float = PROBE_TIMEOUT_S) -> str | None:
    for provider in _PUBLIC_IPV6_PROVIDERS:
        body = _https_body(provider, timeout)
        if not body:
            continue
        for token in body.split():
            try:
                parsed = ipaddress.ip_address(token)
            except ValueError:
                continue
            if parsed.version == 6 and parsed.is_global:
                return str(parsed)
    return None


def detect_netinfo(timeout: float = PROBE_TIMEOUT_S) -> NetInfo:
    """One synchronous, best-effort snapshot of all three families.

    Never raises: each family degrades to ``None`` independently.
    """
    return NetInfo(
        local_ipv4=_detect_local_ipv4(),
        public_ipv4=_detect_public_ipv4(timeout),
        public_ipv6=_detect_public_ipv6(timeout),
        detected_at=time.time(),
    )


# ----------------------------------------------------------------------
# background refresher (service runtime)
# ----------------------------------------------------------------------
class NetInfoRefresher:
    """Pre-detect at service start, then re-check every minute.

    A daemon thread: the process can always exit (systemd stop) without
    waiting for a probe to finish. ``stop()`` cancels the wait early.
    Every cycle refreshes the on-disk snapshot so ``uaeg generate`` (a
    separate process) always reads addresses the SERVICE itself
    observed - including on hosts where the CLI user's network differs
    from the service's (unlikely, but free to get right).
    """

    def __init__(self, interval_s: float = REFRESH_INTERVAL_S) -> None:
        self.interval_s = interval_s
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.latest: NetInfo | None = None
        self.last_error: str | None = None

    def _cycle(self) -> NetInfo:
        info = detect_netinfo()
        self.latest = info
        self.last_error = None
        write_cache(info)
        return info

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                previous = self.latest
                info = self._cycle()
                changed = previous is None or (
                    (info.local_ipv4, info.public_ipv4, info.public_ipv6)
                    != (previous.local_ipv4, previous.public_ipv4, previous.public_ipv6)
                )
                # Every minute at INFO would be 1440 identical journal lines
                # per day; only a change is news.
                log.log(
                    logging.INFO if changed else logging.DEBUG,
                    "netinfo: local=%s public_v4=%s public_v6=%s",
                    info.local_ipv4, info.public_ipv4, info.public_ipv6,
                )
            except Exception as exc:  # noqa: BLE001 - refresher is best-effort
                self.last_error = str(exc)
                log.warning("netinfo refresh failed (non-fatal): %s", exc)
            self._stop.wait(self.interval_s)

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="uaeg-netinfo", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None


#: Module-level handle for tests/CLI inspection of the running refresher.
_refresher: NetInfoRefresher | None = None
_refresher_lock = threading.Lock()


def start_background_refresher(interval_s: float = REFRESH_INTERVAL_S) -> NetInfoRefresher:
    """Start (or return) the singleton background refresher."""
    global _refresher
    with _refresher_lock:
        if _refresher is None:
            _refresher = NetInfoRefresher(interval_s=interval_s)
        _refresher.start()
        return _refresher


def stop_background_refresher() -> None:
    global _refresher
    with _refresher_lock:
        if _refresher is not None:
            _refresher.stop()
            _refresher = None


def effective_netinfo(timeout: float = PROBE_TIMEOUT_S,
                       max_age_s: float = CACHE_TTL_S) -> NetInfo | None:
    """What ``uaeg generate`` should display, in preference order.

    1. A fresh snapshot the running service wrote (no network work).
    2. Otherwise one live detection right now (service down / first run).

    ``None`` only when live detection itself is impossible - the caller
    then renders the unavailable placeholders.
    """
    cached = read_cache(max_age_s=max_age_s)
    if cached is not None:
        return cached
    try:
        return detect_netinfo(timeout=timeout)
    except Exception:  # noqa: BLE001 - display must never crash key creation
        log.exception("live netinfo detection failed")
        return None


def best_endpoint_ip(info: NetInfo | None) -> str | None:
    """The single address ``MCP endpoint`` should be built from.

    Public IPv4 first (the common remote-VPS case), then public IPv6,
    then the local IPv4 (LAN-only deployments). ``None`` when nothing
    was detectable at all.
    """
    if info is None:
        return None
    return info.public_ipv4 or info.public_ipv6 or info.local_ipv4
