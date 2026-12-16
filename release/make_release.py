#!/usr/bin/env python3
"""Build and sign the UAEG release manifest (contract v3, docs/BOOTSTRAP.md).

Run from the repository root BEFORE tagging a release:

    python3 release/make_release.py --key /path/to/uaeg-release-<N>.key

Produces under release/manifests/v<version>/:
  - uaeg-manifest.json      release manifest (asset inventory + updater coords
                            + source pinning + SBOM coordinates)
  - uaeg-manifest.json.sig  Ed25519 signature over the EXACT manifest bytes
  - uaeg-<version>.tar.gz   deterministic source archive (git archive)
  - install.sh.sha256, upgrade.sh.sha256, uaeg-updater-<v>.sh.sha256
    (sha256sum -c compatible sidecars, for human verification)

Enterprise re-audit 2026-12-13 (P1-1): the manifest now pins the ENTIRE
application source, not only the three installer scripts -
  source.git_sha  the exact commit the release is cut from (commit X:
                  code + CI-proven). The updater accepts the staged
                  clone's HEAD being X or X's child (the manifest-
                  artifacts commit Y); a moved tag or a tampered tree
                  still cannot pass (tree-hash comparison)
  source.archive  a deterministic `git archive` tarball shipped as a
                  release asset (the fresh-install path downloads and
                  hash-verifies it instead of the auto-generated GitHub
                  archive that no signature covers)
and, when an SBOM is available (--sbom / uaeg-sbom.cdx.json),
  sbom.sha256/size  so the published SBOM is covered by the publisher
                  signature as well (an attacker cannot swap the SBOM
                  without breaking the manifest signature).

The private signing key is NEVER committed; only the public key lives in
release/keys/. CI verifies the signature with the public key before any
release is published (release.yml).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
UPDATER_INTERFACE = 1


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def read_version() -> str:
    text = (REPO / "pyproject.toml").read_text(encoding="utf-8")
    m = re.search(r'^version\s*=\s*"([^"]+)"', text, re.MULTILINE)
    if not m:
        sys.exit("cannot read version from pyproject.toml")
    return m.group(1)


def git_sha() -> str:
    proc = subprocess.run(
        ["git", "-C", str(REPO), "rev-parse", "HEAD"],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        sys.exit(f"cannot resolve HEAD: {proc.stderr.strip()}")
    return proc.stdout.strip()


def build_source_archive(out_dir: Path, version: str) -> tuple[str, str, int]:
    """Deterministic source archive via git archive (P1-1).

    Returns (path, sha256, size). The archive content is derived from the
    committed tree only (git archive ignores uncommitted changes), so the
    hash pins exactly what the tag will contain.
    """
    archive = out_dir / f"uaeg-{version}.tar.gz"
    proc = subprocess.run(
        [
            "git", "-C", str(REPO), "archive",
            "--format=tar.gz",
            f"--prefix=uaeg-{version}/",
            "-o", str(archive),
            "HEAD",
        ],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        sys.exit(f"git archive failed: {proc.stderr.strip()}")
    return archive.name, sha256_file(archive), archive.stat().st_size


def signing_key_fingerprint(key_path: str) -> str:
    """SHA-256 fingerprint of the public half of the signing key (P2-8:
    key-attribution/rotation auditing)."""
    pub = subprocess.run(
        ["openssl", "pkey", "-in", key_path, "-pubout", "-outform", "DER"],
        capture_output=True,
    )
    if pub.returncode != 0:
        return ""
    return hashlib.sha256(pub.stdout).hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--key",
        default=os.environ.get("UAEG_RELEASE_SIGNING_KEY", ""),
        help="path to the Ed25519 private key (never committed)",
    )
    ap.add_argument(
        "--sbom",
        default="uaeg-sbom.cdx.json",
        help="path to the CycloneDX SBOM to pin in the manifest "
             "(default: uaeg-sbom.cdx.json in the CWD; 'none' to skip)",
    )
    args = ap.parse_args()

    version = read_version()
    updater_name = f"uaeg-updater-{version}.sh"
    files = {
        "install.sh": REPO / "install.sh",
        "upgrade.sh": REPO / "upgrade.sh",
        "updater.sh": REPO / "updater.sh",
    }
    for name, path in files.items():
        if not path.is_file():
            sys.exit(f"missing {name} ({path})")

    out_dir = REPO / "release" / "manifests" / f"v{version}"
    out_dir.mkdir(parents=True, exist_ok=True)

    # P1-1: pin the application source itself.
    sha = git_sha()
    archive_name, archive_sha, archive_size = build_source_archive(out_dir, version)

    manifest = {
        "product": "uaeg",
        "version": version,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "updater": {
            # The updater ships under a versioned asset name; the bytes are
            # exactly the repo's updater.sh.
            "path": updater_name,
            "sha256": sha256_file(files["updater.sh"]),
            "size": files["updater.sh"].stat().st_size,
            "interface": UPDATER_INTERFACE,
        },
        "assets": {
            "install.sh": {
                "sha256": sha256_file(files["install.sh"]),
                "size": files["install.sh"].stat().st_size,
            },
            "upgrade.sh": {
                "sha256": sha256_file(files["upgrade.sh"]),
                "size": files["upgrade.sh"].stat().st_size,
            },
        },
        # P1-1 (enterprise re-audit 2026-12-13): the signed manifest now
        # covers the APPLICATION SOURCE, not only the installer scripts.
        # Consumers: updater.sh verifies its staging clone's HEAD against
        # git_sha; install.sh (fresh installs) downloads the deterministic
        # archive asset and verifies its hash instead of the unsigned
        # GitHub auto-generated tarball.
        "source": {
            "git_sha": sha,
            "archive": {
                "path": archive_name,
                "sha256": archive_sha,
                "size": archive_size,
            },
        },
    }

    # P2-8: attribute the signature to a specific key (rotation auditing).
    if args.key:
        fp = signing_key_fingerprint(args.key)
        if fp:
            manifest["signing_key_fingerprint"] = fp

    # Pin the SBOM into the signed manifest so the published SBOM cannot
    # be swapped without breaking the signature (enterprise program).
    sbom_path = Path(args.sbom)
    if args.sbom != "none" and sbom_path.is_file():
        manifest["sbom"] = {
            "path": "uaeg-sbom.cdx.json",
            "sha256": sha256_file(sbom_path),
            "size": sbom_path.stat().st_size,
        }
        print(f"sbom pinned      : {sbom_path} ({manifest['sbom']['sha256'][:16]}...)")
    elif args.sbom != "none":
        print(
            f"note: SBOM '{args.sbom}' not found - manifest will NOT pin an "
            "SBOM (generate it first: python3 release/make_sbom.py)"
        )

    manifest_path = out_dir / "uaeg-manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )

    # sha256sum -c sidecars (referencing the ASSET names they ship under)
    (out_dir / "install.sh.sha256").write_text(
        f"{manifest['assets']['install.sh']['sha256']}  install.sh\n", encoding="utf-8"
    )
    (out_dir / "upgrade.sh.sha256").write_text(
        f"{manifest['assets']['upgrade.sh']['sha256']}  upgrade.sh\n", encoding="utf-8"
    )
    (out_dir / f"{updater_name}.sha256").write_text(
        f"{manifest['updater']['sha256']}  {updater_name}\n", encoding="utf-8"
    )

    if not args.key:
        print(f"manifest written: {manifest_path}")
        print("NO SIGNATURE: pass --key (or UAEG_RELEASE_SIGNING_KEY) to sign.")
        return 1

    sig_path = out_dir / "uaeg-manifest.json.sig"
    proc = subprocess.run(
        [
            "openssl", "pkeyutl", "-sign",
            "-inkey", args.key,
            "-rawin", "-in", str(manifest_path),
            "-out", str(sig_path),
        ],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        sys.exit(f"openssl signing failed: {proc.stderr.strip()}")

    # Immediate self-verification against ANY committed public key (the
    # signing key decides which one matches; rotation policy in
    # docs/BOOTSTRAP.md).
    verified_with = None
    for pub in sorted((REPO / "release" / "keys").glob("*.pub.pem")):
        proc = subprocess.run(
            [
                "openssl", "pkeyutl", "-verify", "-pubin",
                "-inkey", str(pub),
                "-rawin", "-in", str(manifest_path),
                "-sigfile", str(sig_path),
            ],
            capture_output=True, text=True,
        )
        if proc.returncode == 0:
            verified_with = pub.name
            break
    if verified_with is None:
        sys.exit(
            "self-verification against the committed public keys FAILED - is "
            "the manifest signed with a UAEG release key?"
        )

    print(f"manifest written : {manifest_path}")
    print(f"signature written: {sig_path} (verified against {verified_with})")
    print(f"updater asset    : {updater_name}")
    print(f"source pin       : git_sha={sha[:12]} archive={archive_name} ({archive_sha[:16]}...)")
    # Two-commit release shape (v1.1.4): the manifest pins THIS commit (X)
    # and is committed as X's child (Y); the tag goes on Y.
    print("commit these files, then tag v" + version + " AT THE CHILD COMMIT")
    print("(two-commit release shape: this manifest pins X=" + sha[:12] + ";")
    print(" commit the manifest artifacts as X's child and tag the child Y)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
