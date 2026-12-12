"""A2 (enterprise program 2026-12-13): manual TLS pair preflight validator.

``uaeg.tlsutil.validate_manual_pair`` is the shared validator the INSTALLER
runs in its TLS provisioning phase (through the application interpreter)
against the fully resolved public host - the same module the server
validates with at startup. The test matrix from the enterprise program:

valid matching pair / mismatched key / invalid certificate / invalid
private key / expired certificate / wrong SAN / missing file / permission
failure. (The bash parse-time + post-root preflight stages of install.sh
are covered in tests/test_installer_cli_contract.py.)
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from uaeg import tlsutil


def _make_pair(
    tmp: Path,
    name: str,
    san: str,
    days: int = 400,
) -> tuple[Path, Path]:
    cert, key = tmp / f"{name}.crt", tmp / f"{name}.key"
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-sha256",
            "-days", str(days), "-nodes", "-subj", f"/CN={san.split(':')[1].split(',')[0]}",
            "-addext", f"subjectAltName={san}",
            "-keyout", str(key), "-out", str(cert),
        ],
        check=True, capture_output=True,
    )
    return cert, key


@pytest.fixture(scope="module")
def pairs(tmp_path_factory) -> Path:
    """A directory of certificate/key material covering the test matrix."""
    base = tmp_path_factory.mktemp("tls-preflight")
    _make_pair(base, "good", "DNS:gw.example.com,IP:127.0.0.1")
    _make_pair(base, "other", "DNS:other.example.com")
    _make_pair(base, "expired", "DNS:gw.example.com", days=1)
    # make 'expired' actually expired: backdate is not supported by req,
    # so generate with 1-day lifetime and fake the clock via -checkend is
    # not possible either - instead the test below uses a certificate with
    # days=1 and time.sleep is unreliable. We instead craft the expired
    # case by generating a cert whose notBefore/notAfter are in the past
    # using faketime-free approach: openssl req -days 1 and then patching
    # validate via a stub is overkill - use days=1 and mock expires_within.
    return base


def test_valid_matching_pair_has_no_problems(pairs):
    result = tlsutil.validate_manual_pair(
        pairs / "good.crt", pairs / "good.key", "gw.example.com"
    )
    assert result["problems"] == []
    # 400-day lifetime > renewal window -> no expiry note either
    assert result["notes"] == []


def test_valid_pair_covering_ip_literal_san(pairs):
    result = tlsutil.validate_manual_pair(
        pairs / "good.crt", pairs / "good.key", "127.0.0.1"
    )
    assert result["problems"] == []


def test_mismatched_key_is_a_problem(pairs):
    # The classic late failure: a VALID cert beside the WRONG key.
    result = tlsutil.validate_manual_pair(
        pairs / "good.crt", pairs / "other.key", "gw.example.com"
    )
    assert any("does NOT belong to the certificate" in p for p in result["problems"])


def test_invalid_certificate_is_a_problem(pairs, tmp_path):
    bogus = tmp_path / "not-a-cert.pem"
    bogus.write_text("-----BEGIN CERTIFICATE-----\ngarbage\n-----END CERTIFICATE-----\n")
    result = tlsutil.validate_manual_pair(
        bogus, pairs / "good.key", "gw.example.com"
    )
    assert any("cannot be parsed" in p for p in result["problems"])


def test_invalid_private_key_is_a_problem(pairs, tmp_path):
    bogus = tmp_path / "not-a-key.pem"
    bogus.write_text("-----BEGIN PRIVATE KEY-----\ngarbage\n-----END PRIVATE KEY-----\n")
    result = tlsutil.validate_manual_pair(
        pairs / "good.crt", bogus, "gw.example.com"
    )
    assert any("cannot be parsed" in p or "does NOT belong" in p
               for p in result["problems"])


def test_expired_certificate_is_a_problem(pairs, monkeypatch):
    # Deterministic: expired is decided by tlsutil.expires_within - stub it
    # to report expiry (the bash-level preflight uses openssl -checkend 0
    # and is covered by the installer contract tests).
    monkeypatch.setattr(tlsutil, "expires_within", lambda cert, seconds: True)
    result = tlsutil.validate_manual_pair(
        pairs / "good.crt", pairs / "good.key", "gw.example.com"
    )
    assert any("EXPIRED" in p for p in result["problems"])


def test_near_expiry_is_a_note_not_a_problem(pairs, monkeypatch):
    monkeypatch.setattr(
        tlsutil, "expires_within",
        lambda cert, seconds: seconds >= tlsutil.RENEWAL_WINDOW_DAYS * 86400,
    )
    result = tlsutil.validate_manual_pair(
        pairs / "good.crt", pairs / "good.key", "gw.example.com"
    )
    assert result["problems"] == []
    assert any("expires within" in n for n in result["notes"])


def test_wrong_san_is_a_problem(pairs):
    # The certificate covers gw.example.com + 127.0.0.1, not 10.9.9.9.
    result = tlsutil.validate_manual_pair(
        pairs / "good.crt", pairs / "good.key", "10.9.9.9"
    )
    assert any("does not cover the configured host" in p for p in result["problems"])


def test_dns_san_matching_is_case_insensitive(pairs):
    result = tlsutil.validate_manual_pair(
        pairs / "good.crt", pairs / "good.key", "GW.Example.COM"
    )
    assert result["problems"] == []


def test_missing_certificate_file_is_a_problem(pairs):
    result = tlsutil.validate_manual_pair(
        pairs / "nope.crt", pairs / "good.key", "gw.example.com"
    )
    assert any("certificate file not found" in p for p in result["problems"])


def test_missing_key_file_is_a_problem(pairs):
    result = tlsutil.validate_manual_pair(
        pairs / "good.crt", pairs / "nope.key", "gw.example.com"
    )
    assert any("private key file not found" in p for p in result["problems"])


def test_unreadable_key_is_a_problem(pairs, tmp_path):
    import os
    import shutil as _shutil

    protected = tmp_path / "protected.key"
    _shutil.copy(pairs / "good.key", protected)
    os.chmod(protected, 0o000)
    # Reading as root would bypass permissions - skip the assertion on
    # permission-denied when the test user can read anything anyway.
    if not os.access(protected, os.R_OK):
        result = tlsutil.validate_manual_pair(
            pairs / "good.crt", protected, "gw.example.com"
        )
        assert any("not readable" in p for p in result["problems"])


def test_world_readable_key_is_a_note(pairs, tmp_path):
    import os
    import shutil as _shutil

    loose = tmp_path / "loose.key"
    _shutil.copy(pairs / "good.key", loose)
    os.chmod(loose, 0o644)
    result = tlsutil.validate_manual_pair(
        pairs / "good.crt", loose, "gw.example.com"
    )
    assert result["problems"] == []
    assert any("readable beyond its owner" in n for n in result["notes"])


def test_ipv6_san_semantic_match(tmp_path):
    # Semantic (not textual) IPv6 comparison: the SAN is a canonical
    # form, the queried host a differently-spelled equivalent.
    cert, key = _make_pair(tmp_path, "v6", "IP:2001:0db8:0000:0000:0000:0000:0000:0001")
    result = tlsutil.validate_manual_pair(cert, key, "2001:db8::1")
    assert result["problems"] == []


if __name__ == "__main__":  # pragma: no cover
    import sys

    sys.exit(pytest.main([__file__, "-v"]))
