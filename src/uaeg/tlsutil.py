"""TLS provisioning - the SINGLE source of truth for self-signed certificates.

Both the runtime (``server.py``) and the installer (``install.sh`` calls this
module through the application interpreter) use the helpers here. Previously
the two carried independent, diverging ``openssl req`` invocations:

- the installer emitted ``subjectAltName=DNS:<host>,IP:<host>`` - invalid for
  every host type (a DNS SAN may not be an IP; an IP SAN may not be a name,
  and the comma form breaks for IPv6 literals),
- the installer fell back to a SECOND openssl invocation with NO SAN at all
  when the first failed - producing a certificate no modern client accepts
  (hostname verification is SAN-only since 2017),
- neither side validated a REUSED self-signed pair: after a public_host
  change the old certificate silently kept serving a SAN that no longer
  matched, and expired certificates were never rotated (A3/A4, hardening
  audit 2026-12-13).

Contract implemented here:

- ``build_san`` always produces exactly one correctly typed SAN entry
  (DNS: for hostnames, IP: for IPv4/IPv6 literals).
- ``generate_self_signed`` is atomic (tmp files + chmod + rename), sets
  0600 on the key, and NEVER emits a certificate without a SAN - a
  generation failure is an error, not a degraded fallback.
- ``ensure_self_signed`` implements the reuse policy: an existing pair is
  reused ONLY when it parses, the key matches the certificate, at least one
  SAN matches the configured host, and it does not expire within the renewal
  window. Otherwise the pair is rotated with a loud warning that client
  trust (fingerprint) changes.
- ``url_host`` brackets IPv6 literals for host:port URL formatting.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import subprocess
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("uaeg.tls")

#: Self-signed certificate lifetime (days). 397 stays under the 398-day
#: limit accepted by modern client stacks for publicly trusted chains.
DEFAULT_DAYS = 397

#: A self-signed pair expiring within this many days is proactively rotated
#: (renewal window; mirrors the `uaeg doctor` -checkend warning).
RENEWAL_WINDOW_DAYS = 30

#: Generation must never hang the caller for long; openssl keygen for a
#: 3072-bit RSA key takes a few seconds at most on any supported platform
#: (F7, final audit 2026-12-13: 2048 was below current recommendations; the
#: trust model is pinned-fingerprint, so this is alignment, not urgency).
OPENSSL_TIMEOUT_S = 60


class TlsProvisionError(Exception):
    """Raised when TLS material cannot be provisioned or is unusable."""


# ----------------------------------------------------------------------
# Host classification / SAN / URL formatting
# ----------------------------------------------------------------------
def classify_host(host: str) -> str:
    """Classify a host string: 'dns' | 'ipv4' | 'ipv6'."""
    try:
        ipaddress.IPv4Address(host)
        return "ipv4"
    except ValueError:
        pass
    try:
        ipaddress.IPv6Address(host)
        return "ipv6"
    except ValueError:
        pass
    return "dns"


def build_san(host: str) -> str:
    """Return the single correctly-typed subjectAltName entry for ``host``.

    DNS hostnames get ``DNS:`` SANs; IPv4 and IPv6 literals get ``IP:`` SANs
    (the Common Name is never relied on for hostname verification).
    """
    kind = classify_host(host)
    if kind == "dns":
        return f"DNS:{host}"
    return f"IP:{host}"


def url_host(host: str) -> str:
    """Bracket IPv6 literals for host:port URL formatting (A8)."""
    if classify_host(host) == "ipv6":
        return f"[{host}]"
    return host


def is_loopback_bind(bind: str) -> bool:
    """True when a listener bind only reaches the local machine."""
    if bind in ("localhost",):
        return True
    try:
        return ipaddress.ip_address(bind).is_loopback
    except ValueError:
        return False


# ----------------------------------------------------------------------
# openssl helpers
# ----------------------------------------------------------------------
def _run_openssl(args: list[str], timeout: float = OPENSSL_TIMEOUT_S) -> str:
    try:
        proc = subprocess.run(
            ["openssl", *args], capture_output=True, text=True, timeout=timeout
        )
    except FileNotFoundError as exc:
        raise TlsProvisionError(
            "the openssl binary is not available on this host - install the "
            "openssl package and retry"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise TlsProvisionError(
            f"openssl {' '.join(args[:2])} timed out after {timeout:.0f}s"
        ) from exc
    if proc.returncode != 0:
        raise TlsProvisionError(
            f"openssl {' '.join(args[:3])} failed: {proc.stderr.strip()[:400]}"
        )
    return proc.stdout


def _fsync_dir(path: Path) -> None:
    """Best-effort directory fsync so renames become durable (crash safety)."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def generate_self_signed(
    cert_path: str | os.PathLike[str],
    key_path: str | os.PathLike[str],
    host: str,
    days: int = DEFAULT_DAYS,
) -> None:
    """Atomically generate a self-signed pair covering ``host`` (typed SAN).

    Crash-safety (R-01 re-audit 2026-12-13): two sequential renames can
    never be atomic AS A PAIR - an interruption between them would leave a
    new key beside an old certificate. The staged strategy here:

    1. both files are generated as ``.tmp`` siblings and fsynced to disk
       BEFORE either rename (the staged pair is fully durable first);
    2. the renames are back-to-back with nothing in between that can fail
       except the rename itself;
    3. the parent directory is fsynced afterwards so both renames survive
       a power loss;
    4. recovery: ``ensure_self_signed`` validates the pair on EVERY server
       startup, so an interrupted rotation (mismatched pair) is DETECTED
       and rotated at the next boot - the failure window is self-healing.

    Raises TlsProvisionError on ANY failure - there is deliberately NO
    fallback that would produce a certificate without a SAN (A1: "never
    generate a certificate without a SAN as fallback").
    """
    cert_path = Path(cert_path)
    key_path = Path(key_path)
    cert_path.parent.mkdir(parents=True, exist_ok=True)
    san = build_san(host)
    tmp_cert = cert_path.with_name(cert_path.name + ".tmp")
    tmp_key = key_path.with_name(key_path.name + ".tmp")
    try:
        _run_openssl(
            [
                "req", "-x509", "-newkey", "rsa:3072", "-sha256",
                "-days", str(days), "-nodes",
                "-subj", f"/CN={host}",
                "-addext", f"subjectAltName={san}",
                "-keyout", str(tmp_key), "-out", str(tmp_cert),
            ]
        )
        # fsync the staged pair so the replacement is durable BEFORE it
        # goes live (an interruption must never publish a half-written file).
        for tmp in (tmp_key, tmp_cert):
            fd = os.open(tmp, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        os.chmod(tmp_key, 0o600)
        os.chmod(tmp_cert, 0o644)
        os.replace(tmp_key, key_path)
        os.replace(tmp_cert, cert_path)
        _fsync_dir(cert_path.parent)
    except Exception as exc:
        # Never leave half-generated material behind, and honor the module
        # contract: ANY failure surfaces as TlsProvisionError (callers -
        # the server, the installer - catch exactly that type).
        for tmp in (tmp_cert, tmp_key):
            try:
                os.unlink(tmp)
            except OSError:
                pass
        if isinstance(exc, TlsProvisionError):
            raise
        raise TlsProvisionError(
            f"self-signed generation for {host!r} failed during the atomic "
            f"replacement: {exc}"
        ) from exc


def certificate_summary(cert_path: str | os.PathLike[str]) -> dict[str, Any]:
    """Parse a certificate into a small, log/dashboard-friendly summary.

    Raises TlsProvisionError when the file is not a parseable certificate.
    """
    out = _run_openssl(
        ["x509", "-in", str(cert_path), "-noout", "-subject", "-issuer",
         "-dates", "-fingerprint", "-sha256", "-ext", "subjectAltName"]
    )
    summary: dict[str, Any] = {"path": str(cert_path)}
    san_entries: list[str] = []
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("subject="):
            summary["subject"] = line.split("=", 1)[1]
        elif line.startswith("issuer="):
            summary["issuer"] = line.split("=", 1)[1]
        elif line.startswith("notBefore="):
            summary["not_before"] = line.split("=", 1)[1]
        elif line.startswith("notAfter="):
            summary["not_after"] = line.split("=", 1)[1]
        elif line.startswith("sha256 Fingerprint="):
            summary["fingerprint_sha256"] = line.split("=", 1)[1].replace(":", "").lower()
        elif line and not line.startswith("X509v3"):
            # Continuation lines of the SAN block: "DNS:host, IP Address:1.2.3.4"
            for part in line.split(","):
                part = part.strip()
                if not part:
                    continue
                # openssl prints "IP Address:..." - normalize to "IP:..."
                # so comparisons are stable across openssl versions.
                if part.startswith("IP Address:"):
                    part = "IP:" + part[len("IP Address:"):]
                if ":" in part:
                    san_entries.append(part)
    summary["san"] = san_entries
    return summary


def expires_within(cert_path: str | os.PathLike[str], seconds: int) -> bool:
    """True when the certificate expires within ``seconds`` (openssl -checkend)."""
    try:
        _run_openssl(["x509", "-in", str(cert_path), "-noout", "-checkend", str(seconds)])
        return False
    except TlsProvisionError:
        return True


def key_matches_cert(
    cert_path: str | os.PathLike[str], key_path: str | os.PathLike[str]
) -> bool:
    """True when the private key belongs to the certificate (same public key)."""
    try:
        cert_pub = _run_openssl(["x509", "-in", str(cert_path), "-noout", "-pubkey"])
        key_pub = _run_openssl(["pkey", "-in", str(key_path), "-pubout"])
    except TlsProvisionError:
        return False
    return "".join(cert_pub.split()) == "".join(key_pub.split())


def certificate_covers_host(summary: dict[str, Any], host: str) -> bool:
    """True when one of the certificate's SAN entries matches ``host``.

    IP SANs match IP literals of the same value (v4 and v6, normalized);
    DNS SANs match hostname strings case-insensitively, including RFC 6125
    wildcards (``*.example.com`` covers exactly one left-most label). The
    Common Name is deliberately NOT consulted - modern clients ignore it.
    """
    san = summary.get("san") or []
    want_ip: Any = None
    try:
        want_ip = ipaddress.ip_address(host)
    except ValueError:
        pass
    for entry in san:
        entry_type, _, value = entry.partition(":")
        entry_type = entry_type.strip().lower()
        value = value.strip()
        if want_ip is not None:
            if entry_type == "ip":
                try:
                    if ipaddress.ip_address(value) == want_ip:
                        return True
                except ValueError:
                    continue
        else:
            if entry_type != "dns":
                continue
            pattern, name = value.lower(), host.lower()
            if pattern == name:
                return True
            if pattern.startswith("*."):
                label, _, parent = name.partition(".")
                if label and "." in parent and parent == pattern[2:]:
                    return True
    return False


def validate_self_signed_pair(
    cert_path: str | os.PathLike[str],
    key_path: str | os.PathLike[str],
    host: str,
    renewal_window_days: int = RENEWAL_WINDOW_DAYS,
) -> list[str]:
    """Return the list of problems that make the pair unusable for ``host``.

    An empty list means: parseable, key/cert match, SAN covers the host and
    no expiry within the renewal window.
    """
    cert_path, key_path = Path(cert_path), Path(key_path)
    problems: list[str] = []
    if not cert_path.is_file():
        return [f"certificate file missing: {cert_path}"]
    if not key_path.is_file():
        return [f"private key file missing: {key_path}"]
    try:
        summary = certificate_summary(cert_path)
    except TlsProvisionError as exc:
        return [f"certificate cannot be parsed: {exc}"]
    if not key_matches_cert(cert_path, key_path):
        problems.append(
            "the private key does not match the certificate "
            "(public keys differ)"
        )
    if not certificate_covers_host(summary, host):
        problems.append(
            f"the certificate does not cover the configured host {host!r} "
            f"(SAN: {', '.join(summary.get('san') or []) or 'none'})"
        )
    if expires_within(cert_path, renewal_window_days * 86400):
        problems.append(
            f"the certificate expires within {renewal_window_days} days "
            f"(notAfter={summary.get('not_after')})"
        )
    return problems


def validate_manual_pair(
    cert_path: str | os.PathLike[str],
    key_path: str | os.PathLike[str],
    host: str,
    renewal_window_days: int = RENEWAL_WINDOW_DAYS,
) -> dict[str, Any]:
    """Full preflight for operator-provided (manual) TLS material (A2).

    Returns ``{"problems": [...], "notes": [...]}``:

    - ``problems`` make the pair UNUSABLE for ``host`` and must stop an
      installation before destructive mutations: missing file, unparseable
      certificate/key, cert/key MISMATCH, EXPIRED certificate, SAN not
      covering the host.
    - ``notes`` are advisory: expiry within the renewal window (renewal is
      the operator's job), private key readable beyond its owner.

    This is the SAME semantics the server enforces at startup
    (``server.py`` loads the pair and fails closed on parse/mismatch/
    expiry), exposed as a list so the installer can run it as a preflight
    through the application interpreter. A successful preflight does NOT
    imply a verified service startup - the installer still verifies the
    service at the end of the installation.
    """
    cert_path, key_path = Path(cert_path), Path(key_path)
    problems: list[str] = []
    notes: list[str] = []

    if not cert_path.is_file():
        problems.append(f"certificate file not found: {cert_path}")
        return {"problems": problems, "notes": notes}
    if not key_path.is_file():
        problems.append(f"private key file not found: {key_path}")
        return {"problems": problems, "notes": notes}
    if not os.access(cert_path, os.R_OK):
        problems.append(f"certificate file is not readable: {cert_path}")
        return {"problems": problems, "notes": notes}
    if not os.access(key_path, os.R_OK):
        problems.append(f"private key file is not readable: {key_path}")
        return {"problems": problems, "notes": notes}

    try:
        summary = certificate_summary(cert_path)
    except TlsProvisionError as exc:
        problems.append(
            f"the certificate cannot be parsed: {str(exc).splitlines()[0]} "
            f"({cert_path}) - it is not a valid PEM certificate"
        )
        return {"problems": problems, "notes": notes}

    # Key parse + pair match: the classic preflight failure (a valid cert
    # beside the WRONG key passes existence/parse checks and only explodes
    # at service startup).
    if not key_matches_cert(cert_path, key_path):
        try:
            _run_openssl(["pkey", "-in", str(key_path), "-noout"])
        except TlsProvisionError as exc:
            problems.append(
                f"the private key cannot be parsed: {str(exc).splitlines()[0]} "
                f"({key_path}) - it is not a valid PEM private key"
            )
        else:
            problems.append(
                "the private key does NOT belong to the certificate "
                f"(their public keys differ): cert={cert_path}, "
                f"key={key_path}. Provide the matching pair "
                "(fullchain.pem + privkey.pem come from the same issuance)."
            )
        return {"problems": problems, "notes": notes}

    # Expiry: expired is a hard failure (the server refuses to start with
    # expired manual material); near-expiry is a renewal note.
    if expires_within(cert_path, 0):
        problems.append(
            f"the certificate has EXPIRED (notAfter={summary.get('not_after')}) "
            "- renew it (`certbot renew` or replace the pair) and re-run"
        )
    elif expires_within(cert_path, renewal_window_days * 86400):
        notes.append(
            f"the certificate expires within {renewal_window_days} days "
            f"(notAfter={summary.get('not_after')}) - plan the renewal"
        )

    # SAN coverage of the configured host: installers must catch this
    # BEFORE mutating (hosted clients will fail hostname verification
    # otherwise; the runtime warns, the installer refuses).
    if not certificate_covers_host(summary, host):
        problems.append(
            f"the certificate does not cover the configured host {host!r} "
            f"(SAN: {', '.join(summary.get('san') or []) or 'none'}). "
            "Fix with --public-ip/--domain matching the certificate, or "
            "provide a certificate whose SAN covers the host."
        )

    # Private-key permission hygiene (advisory: the service runs as root
    # and can read 0600 files; world/group readable key material is a
    # local-privilege risk worth refusing to stay silent about).
    try:
        mode = os.stat(key_path).st_mode & 0o777
    except OSError:
        mode = None
    if mode is not None and mode & 0o044:
        notes.append(
            f"the private key is readable beyond its owner "
            f"(mode {oct(mode)[2:]}): {key_path} - tighten it: "
            f"chmod 0600 {key_path}"
        )

    return {"problems": problems, "notes": notes}


def ensure_self_signed(
    cert_path: str | os.PathLike[str],
    key_path: str | os.PathLike[str],
    host: str,
    days: int = DEFAULT_DAYS,
    renewal_window_days: int = RENEWAL_WINDOW_DAYS,
    warn: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Provision a self-signed pair for ``host``; reuse only when VALID.

    Returns ``{"action": "generated" | "reused" | "rotated",
    "fingerprint": ..., "reason": ...}``. The caller is expected to surface
    ``rotated`` events loudly: a rotation changes the certificate
    fingerprint, which invalidates any client-side pinned trust (A4 - never
    replace a certificate silently).
    """
    warn = warn or (lambda msg: log.warning("%s", msg))
    cert_path, key_path = Path(cert_path), Path(key_path)

    # Recover from an interrupted rotation (R-01b): a crash between the
    # two renames leaves the pair mismatched; stale .tmp siblings from a
    # crash BEFORE the renames linger otherwise. Clean them up (the pair
    # itself is validated below and rotated when unusable).
    for stale in (cert_path, key_path):
        for tmp in (stale.with_name(stale.name + ".tmp"),):
            try:
                if tmp.is_file():
                    os.unlink(tmp)
            except OSError:
                pass

    if cert_path.is_file() and key_path.is_file():
        problems = validate_self_signed_pair(
            cert_path, key_path, host, renewal_window_days
        )
        if not problems:
            summary = certificate_summary(cert_path)
            return {
                "action": "reused",
                "fingerprint": summary.get("fingerprint_sha256"),
                "reason": "existing certificate is valid and covers the host",
            }
        # Rotation required. The fingerprint WILL change - say it loudly so
        # operators know why previously-trusting clients now warn.
        old_fp = None
        try:
            old_fp = certificate_summary(cert_path).get("fingerprint_sha256")
        except TlsProvisionError:
            pass
        generate_self_signed(cert_path, key_path, host, days)
        new_fp = certificate_summary(cert_path).get("fingerprint_sha256")
        warn(
            "self-signed certificate ROTATED (fingerprint "
            f"{str(old_fp)[:16]}... -> {str(new_fp)[:16]}...). Clients that "
            "trusted the previous fingerprint must re-import it. Reasons: "
            + "; ".join(problems)
        )
        return {
            "action": "rotated",
            "fingerprint": new_fp,
            "reason": "; ".join(problems),
        }

    generate_self_signed(cert_path, key_path, host, days)
    summary = certificate_summary(cert_path)
    return {
        "action": "generated",
        "fingerprint": summary.get("fingerprint_sha256"),
        "reason": "no self-signed certificate existed",
    }


def expiry_warning_if_due(
    cert_path: str | os.PathLike[str],
    renewal_window_days: int = RENEWAL_WINDOW_DAYS,
) -> str | None:
    """Return a human warning when a certificate is close to expiry, else None."""
    cert_path = Path(cert_path)
    if not cert_path.is_file():
        return None
    try:
        summary = certificate_summary(cert_path)
    except TlsProvisionError:
        return f"certificate {cert_path} cannot be parsed"
    if expires_within(cert_path, renewal_window_days * 86400):
        return (
            f"certificate {cert_path} expires within {renewal_window_days} "
            f"days (notAfter={summary.get('not_after')}) - renew it"
        )
    return None


# Kept for callers that want the certificate's textual SAN for display.
def describe_san(cert_path: str | os.PathLike[str]) -> str:
    try:
        return ", ".join(certificate_summary(cert_path).get("san") or [])
    except TlsProvisionError:
        return "unavailable"
