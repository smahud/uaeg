"""R-02 (re-audit 2026-12-13): installer hostname / certificate consistency.

Incident class: an installation configured for a hostname (domain) is
re-run/reconfigured with ``--self-signed`` and NO ``--domain`` /
``--public-ip``. The installer used to auto-DETECT an address and mint the
certificate for that detected address while the configuration silently kept
its old ``public_host`` - leaving certificate SAN and ``public_host`` in
permanent disagreement (hosted clients fail hostname verification, doctor
reports a mismatch).

Contract under test (locked by this suite):

1. an existing configured hostname is PRESERVED across the reconfiguration
   (no silent change of a production hostname);
2. the minted certificate covers the host the CONFIG keeps using, so SAN
   and ``public_host`` always agree;
3. an explicit ``--public-ip`` still replaces the host (explicit intent);
4. configuration, keys and database survive the upgrade.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
INSTALLER = REPO / "install.sh"

MCP_PORT = 3962
DASH_PORT = 3963
DOMAIN = "gw.example.com"


# ----------------------------------------------------------------------
# Fixtures: a clean source tree + a patched installer placed INSIDE it
# (a standalone script would fetch the pinned RELEASE tag from GitHub,
# which does not exist for unreleased HEAD - the CI installer job runs the
# patched script from the checkout for the same reason).
# ----------------------------------------------------------------------
@pytest.fixture(scope="module")
def base(tmp_path_factory) -> Path:
    b = tmp_path_factory.mktemp("uaeg-hostname-e2e")
    (b / "bin").mkdir()
    (b / "sbin").mkdir()
    return b


@pytest.fixture(scope="module")
def source_tree(tmp_path_factory) -> Path:
    """A git-archive copy of the repository (no .git, clean status)."""
    tree = tmp_path_factory.mktemp("uaeg-source")
    archive = subprocess.run(
        ["git", "-C", str(REPO), "archive", "HEAD"],
        capture_output=True, check=True, timeout=120,
    )
    subprocess.run(
        ["tar", "-x", "-C", str(tree)],
        input=archive.stdout, check=True, timeout=120,
    )
    return tree


@pytest.fixture(scope="module")
def installer(base, source_tree) -> Path:
    """Root-check-disabled installer copy inside the source tree (CI
    ``installer`` job patch)."""
    patched = source_tree / "install-test.sh"
    proc = subprocess.run(
        ["sed",
         "-e", r"s|^if \[\[ \$EUID -ne 0 \]\]; then|if false; then|",
         "-e", r's|^  die "this installer must run as root.*|  :|',
         "-e", r"/^pkg_refresh()/,/^}/c\pkg_refresh() { :; }",
         "-e", r"/^pkg_install()/,/^}/c\pkg_install() { :; }",
         "-e", r"s|^apt-get update -qq$|:|",
         "-e", r"s|^apt-get install -y -qq python3 python3-venv openssl curl >/dev/null$|:|",
         "-e", rf's|^ln -sf "\$VENV_DIR/bin/uaeg" /usr/local/bin/uaeg$|ln -sf "$VENV_DIR/bin/uaeg" "{base}/bin/uaeg"|',
         "-e", rf"s|/usr/local/sbin/uaeg-upgrade|{base}/sbin/uaeg-upgrade|g",
         str(INSTALLER)],
        capture_output=True, text=True, check=True,
    )
    patched.write_text(proc.stdout)
    return patched


class Install:
    def __init__(self, base: Path):
        self.base = base
        self.install_dir = base / "opt" / "uaeg"
        self.config_dir = base / "etc" / "uaeg"
        self.data_dir = base / "var" / "lib" / "uaeg"
        self.config_file = self.config_dir / "config.json"
        self.venv_python = self.install_dir / ".venv" / "bin" / "python"

    def target_args(self) -> list[str]:
        return [
            "--install-dir", str(self.install_dir),
            "--config-dir", str(self.config_dir),
            "--data-dir", str(self.data_dir),
            "--no-service", "--yes",
        ]

    def run_installer(self, script: Path, *args: str) -> subprocess.CompletedProcess:
        env = {**os.environ, "UAEG_SYSTEM_UAEG_BIN": str(self.base / "bin" / "uaeg")}
        return subprocess.run(
            ["bash", str(script), *args],
            capture_output=True, text=True, timeout=420,
            cwd=str(script.parent), env=env,
        )

    def uaeg(self, *args: str) -> subprocess.CompletedProcess:
        env = {
            **os.environ,
            "UAEG_CONFIG": str(self.config_file),
            "UAEG_DATA_DIR": str(self.data_dir),
        }
        proc = subprocess.run(
            [str(self.venv_python), "-m", "uaeg", *args],
            capture_output=True, timeout=120, env=env,
        )
        proc.stdout = proc.stdout.decode("utf-8", errors="replace")  # type: ignore[assignment]
        proc.stderr = proc.stderr.decode("utf-8", errors="replace")  # type: ignore[assignment]
        return proc  # type: ignore[return-value]

    def config(self) -> dict:
        return json.loads(self.config_file.read_text(encoding="utf-8"))

    def cert_summary(self) -> dict:
        """SAN + expiry of the live self-signed certificate via tlsutil."""
        env = {
            **os.environ,
            "UAEG_CONFIG": str(self.config_file),
            "UAEG_DATA_DIR": str(self.data_dir),
        }
        code = (
            "import json,sys;"
            "from uaeg import tlsutil;"
            f"c=tlsutil.certificate_summary({str(self.data_dir / 'tls' / 'self-signed.crt')!r});"
            "print(json.dumps(c.get('san')))"
        )
        proc = subprocess.run(
            [str(self.venv_python), "-c", code],
            capture_output=True, timeout=60, env=env,
        )
        return json.loads(proc.stdout.decode())


@pytest.fixture(scope="module")
def install(base) -> Install:
    return Install(base)


@pytest.fixture(scope="module")
def reconfigured(installer, install) -> Install:
    """Fresh self-signed install (IP host) -> switch config to a domain ->
    re-run with --self-signed and NO host flags (the R-02 scenario)."""
    # -- Phase 1: fresh install with an explicit IP host --
    proc = install.run_installer(
        installer,
        "--port", str(MCP_PORT), "--dashboard-port", str(DASH_PORT),
        "--dashboard-bind", "loopback",
        "--public-ip", "127.0.0.1", "--self-signed",
        *install.target_args(),
    )
    assert proc.returncode == 0, proc.stderr
    assert install.config()["public_host"] == "127.0.0.1"

    # -- Phase 2: operator moves the install to a domain, with live data --
    proc = install.uaeg("generate", "--name", "hostname-e2e-key")
    assert proc.returncode == 0, proc.stderr
    install.secret = next(  # type: ignore[attr-defined]
        line.strip() for line in proc.stdout.splitlines()
        if line.strip().startswith("uaeg_")
    )
    proc = install.uaeg("config", "set", "public_host", DOMAIN)
    assert proc.returncode == 0, proc.stderr
    assert install.config()["public_host"] == DOMAIN

    # -- Phase 3: re-run with --self-signed, NO --domain/--public-ip --
    proc = install.run_installer(
        installer,
        "--port", str(MCP_PORT), "--dashboard-port", str(DASH_PORT),
        "--dashboard-bind", "loopback",
        "--self-signed",
        *install.target_args(),
    )
    assert proc.returncode == 0, proc.stderr
    return install


# ----------------------------------------------------------------------
# The contract
# ----------------------------------------------------------------------
def test_r02_config_host_preserved_across_reconfiguration(reconfigured):
    """The production hostname must not silently change on a re-run."""
    assert reconfigured.config()["public_host"] == DOMAIN


def test_r02_certificate_covers_the_configured_host(reconfigured):
    """The minted certificate must cover the host the CONFIG uses (SAN ==
    public_host): no address-detection mismatch after the upgrade."""
    san = reconfigured.cert_summary()
    assert "DNS:" + DOMAIN in san, f"certificate SAN {san} does not cover {DOMAIN}"


def test_r02_no_ip_san_leaked_into_the_certificate(reconfigured):
    """The old defect minted a SAN for the auto-detected address while the
    config kept the domain; that divergence is gone."""
    san = reconfigured.cert_summary()
    assert all(entry.startswith("DNS:") for entry in san), (
        f"unexpected non-DNS SAN entries for a domain-host install: {san}"
    )


def test_r02_explicit_public_ip_still_replaces_the_host(installer, install):
    """Explicit intent still wins: --public-ip replaces the configured host
    and the certificate follows it (R-02 requirement: handle explicit
    --domain/--public-ip correctly)."""
    proc = install.run_installer(
        installer,
        "--port", str(MCP_PORT), "--dashboard-port", str(DASH_PORT),
        "--dashboard-bind", "loopback",
        "--public-ip", "127.0.0.1", "--self-signed",
        *install.target_args(),
    )
    assert proc.returncode == 0, proc.stderr
    assert install.config()["public_host"] == "127.0.0.1"
    san = install.cert_summary()
    assert "IP:127.0.0.1" in san, f"certificate SAN {san} does not cover 127.0.0.1"


def test_r02_upgrade_preserved_data_and_keys(reconfigured):
    """Configuration, database and agent keys survive the reconfiguration
    (FR-003: an agent key minted before the re-run keeps working)."""
    cfg = reconfigured.config()
    assert cfg["mcp"]["port"] == MCP_PORT
    assert cfg["dashboard"]["port"] == DASH_PORT
    assert (reconfigured.data_dir / "uaeg.db").is_file(), "database must survive"
    # The key minted in phase 2 still authenticates against the surviving DB.
    import sqlite3

    con = sqlite3.connect(str(reconfigured.data_dir / "uaeg.db"))
    try:
        rows = con.execute(
            "SELECT key_id, status FROM keys ORDER BY key_id"
        ).fetchall()
    finally:
        con.close()
    assert rows and all(status == "active" for _, status in rows), rows
    proc = reconfigured.uaeg("keys", "list")
    assert proc.returncode == 0, proc.stderr
    assert "hostname-e2e-key" in proc.stdout, proc.stdout
