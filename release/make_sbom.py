#!/usr/bin/env python3
"""Generate a CycloneDX 1.5 SBOM for UAEG from the project metadata (A5).

Supply-chain hardening (enterprise program 2026-12-13): releases carry a
machine-readable software bill of materials describing the application
itself and its pinned runtime dependencies. The generator is deliberately
dependency-free (stdlib only) so it can run in CI and at release time
without pulling third-party tooling into the trust chain: the component
list comes from pyproject.toml - the SAME single source of truth the
pip-audit CI gate audits - plus the Python version constraint.

Usage:
    python3 release/make_sbom.py [--out PATH]

The SBOM is a claim by the publisher about its OWN dependency pins; it is
not a vulnerability report (pip-audit covers that separately).
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import re
import sys
import uuid
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PYPROJECT = REPO / "pyproject.toml"

LICENSE_MAP = {
    # SPDX ids for the pinned runtime dependencies (license expressions
    # verified against the projects' packaging metadata 2026-12-13).
    "mcp": "MIT",
    "starlette": "BSD-3-Clause",
    "uvicorn": "BSD-3-Clause",
}


def _pyproject_metadata() -> dict:
    """Minimal stdlib TOML subset parse: [project] name/version/license/
    requires-python/dependencies from pyproject.toml."""
    if not PYPROJECT.is_file():
        raise SystemExit(f"error: {PYPROJECT} not found - run from the repository")
    section = None
    fields: dict[str, str | list[str]] = {}
    for raw in PYPROJECT.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1]
            continue
        if section != "project" or "=" not in line:
            continue
        key, value = (part.strip() for part in line.split("=", 1))
        if key == "dependencies":
            # multi-line string array
            fields[key] = []
        elif key in ("name", "version", "license", "requires-python"):
            fields[key] = value.strip().strip('"').strip("'")
    # dependencies: parse the multi-line array explicitly
    text = PYPROJECT.read_text(encoding="utf-8")
    match = re.search(
        r"^dependencies\s*=\s*\[(.*?)\]", text, re.S | re.M
    )
    if match:
        fields["dependencies"] = re.findall(r'"([^"]+)"', match.group(1))
    for required in ("name", "version"):
        if required not in fields:
            raise SystemExit(f"error: pyproject.toml lacks project.{required}")
    return fields


def _split_requirement(req: str) -> tuple[str, str]:
    """'mcp==1.30.0' -> ('mcp', '1.30.0'); unpinned -> ('name', '')."""
    if "==" in req:
        name, version = req.split("==", 1)
        return name.strip(), version.strip()
    if ">=" in req:
        return req.split(">=", 1)[0].strip(), ""
    if "~=" in req:
        return req.split("~=", 1)[0].strip(), ""
    return req.strip(), ""


def build_sbom() -> dict:
    meta = _pyproject_metadata()
    now = datetime.datetime.now(datetime.timezone.utc)
    serial = uuid.uuid5(uuid.NAMESPACE_URL, f"uaeg/{meta['version']}@{now:%Y-%m-%d}")
    components = [
        {
            "type": "application",
            "bom-ref": f"pkg:pypi/uaeg@{meta['version']}",
            "name": meta["name"],
            "version": meta["version"],
            "licenses": [{"license": {"id": "MIT"}}],
            "purl": f"pkg:pypi/uaeg@{meta['version']}",
            "description": (
                "UAEG - Universal Agent Execution Gateway: MCP-over-HTTPS "
                "bridge from hosted AI agents to native execution on a "
                "Linux VPS"
            ),
        }
    ]
    for req in meta.get("dependencies", []) or []:
        name, version = _split_requirement(req)
        component = {
            "type": "library",
            "bom-ref": f"pkg:pypi/{name}@{version}" if version else f"pkg:pypi/{name}",
            "name": name,
            "purl": f"pkg:pypi/{name}" + (f"@{version}" if version else ""),
        }
        if version:
            component["version"] = version
        if name in LICENSE_MAP:
            component["licenses"] = [{"license": {"id": LICENSE_MAP[name]}}]
        components.append(component)
    if meta.get("requires-python"):
        components.append(
            {
                "type": "framework",
                "bom-ref": "pkg:generic/python-language",
                "name": "python",
                "version": str(meta["requires-python"]),
                "description": f"requires-python constraint: {meta['requires-python']}",
            }
        )
    return {
        "bomFormat": "CycloneDX",
        "specVersion": "1.5",
        "serialNumber": f"urn:uuid:{serial}",
        "metadata": {
            "timestamp": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "component": {
                "type": "application",
                "name": f"{meta['name']} SBOM",
                "version": meta["version"],
            },
            "tools": [
                {
                    "vendor": "uaeg",
                    "name": "release/make_sbom.py",
                    "version": "1.0.0",
                }
            ],
        },
        "components": components,
    }


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--out", default="uaeg-sbom.cdx.json",
        help="output file (default: uaeg-sbom.cdx.json in the CWD)",
    )
    args = parser.parse_args(argv)
    sbom = build_sbom()
    out = Path(args.out)
    out.write_text(json.dumps(sbom, indent=2) + "\n", encoding="utf-8")
    digest = hashlib.sha256(out.read_bytes()).hexdigest()
    print(f"SBOM written: {out} ({len(sbom['components'])} components)")
    print(f"sha256: {digest}")
    # Self-check: the SBOM must carry every pinned runtime dependency.
    names = {c["name"] for c in sbom["components"]}
    for req in _pyproject_metadata().get("dependencies", []) or []:
        dep = _split_requirement(req)[0]
        if dep not in names:
            print(f"error: dependency {dep} missing from the SBOM", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
