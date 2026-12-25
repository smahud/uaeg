"""The release keyring exists in four places; they must never drift apart.

A key left behind in one of them stays trusted after its retirement.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
MANIFESTS = REPO / "release" / "manifests"
RETIRED = {1, 2, 3}


def _embedded(script: str) -> dict[int, str]:
    text = (REPO / script).read_text(encoding="utf-8")
    keys = re.findall(
        r'^_TRUSTED_KEY_(\d+)="(-----BEGIN PUBLIC KEY-----\n.+\n-----END PUBLIC KEY-----)"',
        text, re.MULTILINE,
    )
    return {int(number): pem for number, pem in keys}


def _committed() -> dict[int, str]:
    return {
        int(re.search(r"uaeg-release-(\d+)", p.name).group(1)): p.read_text().strip()
        for p in (REPO / "release" / "keys").glob("*.pub.pem")
    }


def test_all_keyrings_are_identical():
    committed = _committed()
    assert _embedded("install.sh") == committed
    assert _embedded("upgrade.sh") == committed
    workflow = (REPO / ".github/workflows/release.yml").read_text()
    loop = re.search(r"for k in ([\d ]+); do", workflow).group(1)
    assert {int(k) for k in loop.split()} == set(committed)
    ids = re.search(
        r'^BOOTSTRAP_KEY_IDS="(.+)"', (REPO / "upgrade.sh").read_text(), re.MULTILINE
    ).group(1)
    assert ids.split(",") == [f"uaeg-release-{k}" for k in sorted(committed)]


@pytest.mark.parametrize(("script", "loads"), [("install.sh", 2), ("upgrade.sh", 1)])
def test_every_embedded_key_is_loaded_for_verification(script, loads):
    text = (REPO / script).read_text(encoding="utf-8")
    written = re.findall(r'"\$_TRUSTED_KEY_(\d+)" > "[^"]*/(\d+)\.pub"', text)
    assert sorted(written) == sorted(
        [(str(k), str(k)) for k in _embedded(script)] * loads
    )


def test_retired_keys_are_gone():
    assert not RETIRED & set(_committed())


@pytest.mark.parametrize(
    ("release", "trusted"),
    [("v0.3.3", False), ("v0.3.5", False), ("v0.4.0", False),
     ("v0.4.1", True), ("v1.0.0", True), ("v1.1.7", True)],
)
def test_real_manifests_against_the_embedded_keyring(tmp_path, release, trusted):
    accepted = False
    for number, pem in _embedded("upgrade.sh").items():
        key = tmp_path / f"{number}.pub"
        key.write_text(pem + "\n")
        accepted |= subprocess.run(
            ["openssl", "pkeyutl", "-verify", "-pubin", "-inkey", key, "-rawin",
             "-in", MANIFESTS / release / "uaeg-manifest.json",
             "-sigfile", MANIFESTS / release / "uaeg-manifest.json.sig"],
            capture_output=True,
        ).returncode == 0
    assert accepted is trusted
