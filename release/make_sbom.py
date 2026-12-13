#!/usr/bin/env python3
"""Generate a COMPLETE CycloneDX 1.5 SBOM for UAEG (A5 + enterprise re-audit
2026-12-13, SBOM completeness fix).

Enterprise requirements (program section 7.2) and what changed vs. the v1
generator:

- v1 listed ONLY the three direct pins from pyproject.toml (~4 components)
  and DESCRIBED that as the SBOM. The real deployment ships ~29
  distributions; security-relevant transitives (anyio, httpx, pydantic,
  cryptography, PyJWT, ...) were entirely absent.
- v2 resolves the ACTUAL INSTALLED ENVIRONMENT: it walks the dependency
  graph from the installed `uaeg` distribution via importlib.metadata
  (Requires-Dist), recording every transitive distribution with its
  RESOLVED version, purl, license metadata (from the installed dist), a
  per-component content hash (SHA-256 of the dist METADATA - a verifiable
  identity of the installed release), and the full dependency RELATIONSHIP
  graph (CycloneDX `dependencies`).
- The generator is still stdlib-only so it can run in CI and at release
  time without pulling third-party tooling into the trust chain.
- It FAILS CLOSED: if the environment does not have `uaeg` installed (the
  one distribution the SBOM describes), it exits non-zero instead of
  emitting a degenerate direct-deps-only document.

Usage (in an environment where the package is installed - exactly what CI
and the release workflow do):

    pip install -e .
    python3 release/make_sbom.py [--out PATH] [--environment/--pins-only]

The SBOM is a claim by the publisher about its own dependency closure; it
is not a vulnerability report (pip-audit covers that separately).
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import importlib.metadata as im
import json
import re
import sys
import uuid
from email.message import Message
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PYPROJECT = REPO / "pyproject.toml"

# SPDX ids for components whose packaging metadata lacks a machine-readable
# license (fallback only; the primary source is the installed metadata).
LICENSE_FALLBACK = {
    "mcp": "MIT",
    "starlette": "BSD-3-Clause",
    "uvicorn": "BSD-3-Clause",
    "uaeg": "MIT",
}


def _pyproject_fields() -> dict:
    """[project] name/version/requires-python/dependencies (stdlib parse)."""
    if not PYPROJECT.is_file():
        raise SystemExit(f"error: {PYPROJECT} not found - run from the repository")
    text = PYPROJECT.read_text(encoding="utf-8")
    fields: dict[str, object] = {}
    for key in ("name", "version", "requires-python"):
        m = re.search(rf'^{key}\s*=\s*"([^"]+)"', text, re.M)
        if m:
            fields[key] = m.group(1)
    m = re.search(r"^dependencies\s*=\s*\[(.*?)\]", text, re.S | re.M)
    if m:
        fields["dependencies"] = re.findall(r'"([^"]+)"', m.group(1))
    if "name" not in fields or "version" not in fields:
        raise SystemExit("error: pyproject.toml lacks project.name/version")
    return fields


def _parse_requirement(req: str) -> tuple[str, set[str]]:
    """(name, extras) from a Requires-Dist entry.

    `pyjwt[crypto]>=2.10.1` -> ('pyjwt', {'crypto'}) - the extra REQUEST on a
    dependency activates that extra's own dependencies in the closure
    (pyjwt[crypto] pulls cryptography).
    """
    m = re.match(r"^([A-Za-z0-9._-]+)(\[[^]]*\])?", req.strip())
    if not m:
        return ("", set())
    name = m.group(1).lower()
    extras: set[str] = set()
    if m.group(2):
        extras = {e.strip().lower() for e in m.group(2)[1:-1].split(",") if e.strip()}
    return (name, extras)


def _gated_extra(req: str) -> str | None:
    """The extra gate of a requirement ('extra == "cli"'), or None.

    A requirement gated on an extra is only installed when THAT extra of
    the parent distribution was requested (e.g. pyjwt's crypto extra pulls
    cryptography only when pyjwt[crypto] is required).
    """
    m = re.search(r'extra\s*==\s*["\']([^"\']+)["\']', req)
    return m.group(1).strip().lower() if m else None


def _license_of(meta: Message, name: str) -> list[dict]:
    """License expression list from installed metadata, with fallback."""
    lic = (meta.get("License-Expression") or "").strip()
    if not lic:
        lic = (meta.get("License") or "").strip()
    if lic and lic != "UNKNOWN" and len(lic) < 80 and "\n" not in lic:
        return [{"license": {"name": lic}}]
    # classifiers fallback (e.g. 'License :: OSI Approved :: MIT License')
    for classifier in meta.get_all("Classifier") or []:
        if classifier.startswith("License :: OSI Approved :: "):
            return [{"license": {"name": classifier.rsplit(":: ", 1)[-1]}}]
    if name in LICENSE_FALLBACK:
        return [{"license": {"id": LICENSE_FALLBACK[name]}}]
    return []


def _metadata_sha256(dist: im.Distribution) -> str:
    """SHA-256 of the installed distribution's METADATA - a verifiable
    content identity of the exact installed release (build metadata)."""
    try:
        return hashlib.sha256(dist.read_text("METADATA").encode("utf-8")).hexdigest()
    except (OSError, AttributeError, Exception):
        return ""


def _purl(name: str, version: str) -> str:
    return f"pkg:pypi/{name}@{version}" if version else f"pkg:pypi/{name}"


def resolve_environment_closure(app_name: str) -> tuple[dict, dict]:
    """Walk the installed dependency graph from the app distribution.

    Returns (dists_by_name, graph) where graph maps name -> set of direct
    dependency names. Extras requested on a requirement (e.g.
    `pyjwt[crypto]`) activate that dependency's extra, so its extra-gated
    requirements (cryptography) are part of the runtime closure.
    """
    try:
        app = im.distribution(app_name)
    except im.PackageNotFoundError:
        raise SystemExit(
            f"error: the application distribution '{app_name}' is not installed "
            "in this environment.\nThe enterprise SBOM must describe the ACTUAL "
            "resolved environment: run `pip install -e .` first (CI and the "
            "release workflow do exactly that).\nRefusing to emit a "
            "direct-dependencies-only SBOM (fail closed)."
        )

    dists_by_name: dict[str, im.Distribution] = {app_name.lower(): app}
    graph: dict[str, set[str]] = {app_name.lower(): set()}
    # extras activated per distribution (pyjwt -> {crypto})
    active_extras: dict[str, set[str]] = {}

    def register_dep(here: str, req: str) -> bool:
        """Record one requirement edge; True when a NEW dist joined."""
        name, extras = _parse_requirement(req)
        if not name:
            return False
        graph.setdefault(here, set()).add(name)
        if extras:
            active_extras.setdefault(name, set()).update(extras)
        if name in dists_by_name:
            return False
        try:
            dep_dist = im.distribution(name)
        except im.PackageNotFoundError:
            return False  # declared but not installed: not part of the closure
        dists_by_name[name] = dep_dist
        graph.setdefault(name, set())
        return True

    # Fixed-point expansion: extras discovered for an already-expanded
    # distribution (pyjwt[crypto] -> pyjwt gained the crypto gate AFTER its
    # first expansion) require re-expansion of that distribution.
    changed = True
    guard = 0
    while changed and guard < 16:
        changed = False
        guard += 1
        for name, dist in list(dists_by_name.items()):
            activated = active_extras.get(name, set())
            for req in (dist.requires or []):
                gate = _gated_extra(req)
                if gate is not None and gate not in activated:
                    continue  # extra not requested for this distribution
                if register_dep(name, req):
                    changed = True
    return dists_by_name, graph


def build_sbom() -> dict:
    fields = _pyproject_fields()
    app_name = str(fields["name"])
    app_version = str(fields["version"])
    dists, graph = resolve_environment_closure(app_name)

    now = datetime.datetime.now(datetime.timezone.utc)
    serial = uuid.uuid5(uuid.NAMESPACE_URL, f"uaeg/{app_version}@{now:%Y-%m-%d}")

    app_purl = _purl(app_name, app_version)
    components: list[dict] = [
        {
            "type": "application",
            "bom-ref": app_purl,
            "name": app_name,
            "version": app_version,
            "licenses": [{"license": {"id": "MIT"}}],
            "purl": app_purl,
            "description": (
                "UAEG - Universal Agent Execution Gateway: MCP-over-HTTPS "
                "bridge from hosted AI agents to native execution on a "
                "Linux VPS"
            ),
        }
    ]
    for name in sorted(dists):
        if name == app_name.lower():
            continue
        dist = dists[name]
        version = dist.version
        purl = _purl(name, version)
        component: dict = {
            "type": "library",
            "bom-ref": purl,
            "name": name,
            "version": version,
            "purl": purl,
            "scope": "required",
        }
        lic = _license_of(dist.metadata, name)
        if lic:
            component["licenses"] = lic
        meta_sha = _metadata_sha256(dist)
        if meta_sha:
            component["hashes"] = [{"alg": "SHA-256", "content": meta_sha}]
            component["properties"] = [
                {
                    "name": "uaeg:dist-metadata-sha256",
                    "value": meta_sha,
                }
            ]
        components.append(component)

    # Python runtime component: the ACTUAL interpreter version of the
    # resolved environment (v1 recorded only the constraint string).
    components.append(
        {
            "type": "framework",
            "bom-ref": "pkg:generic/python-language",
            "name": "python",
            "version": ".".join(str(p) for p in sys.version_info[:3]),
            "description": (
                f"interpreter of the resolved release environment "
                f"(pyproject constraint: {fields.get('requires-python', 'n/a')})"
            ),
        }
    )

    # Dependency relationship graph (CycloneDX `dependencies`): app ->
    # direct deps, each component -> its resolved runtime deps.
    dependencies = [
        {
            "ref": app_purl,
            "dependsOn": sorted(_purl(d, dists[d].version) for d in graph.get(app_name.lower(), set())),
        }
    ]
    for name in sorted(dists):
        if name == app_name.lower():
            continue
        purl = _purl(name, dists[name].version)
        deps = sorted(
            _purl(d, dists[d].version)
            for d in graph.get(name, set())
            if d in dists
        )
        dependencies.append({"ref": purl, "dependsOn": deps})

    return {
        "bomFormat": "CycloneDX",
        "specVersion": "1.5",
        "serialNumber": f"urn:uuid:{serial}",
        "metadata": {
            "timestamp": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "component": {
                "type": "application",
                "name": f"{app_name} SBOM",
                "version": app_version,
            },
            "tools": [
                {
                    "vendor": "uaeg",
                    "name": "release/make_sbom.py",
                    "version": "2.0.0",
                }
            ],
            "properties": [
                {
                    "name": "uaeg:sbom-scope",
                    "value": "full-runtime-closure (resolved environment)",
                }
            ],
        },
        "components": components,
        "dependencies": dependencies,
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

    n_components = len(sbom["components"])
    n_libs = sum(1 for c in sbom["components"] if c["type"] == "library")
    print(f"SBOM written: {out} ({n_components} components, {n_libs} python libraries)")
    print(f"sha256: {digest}")

    # Self-checks (fail closed):
    # 1) every pinned runtime dependency from pyproject must be present.
    names = {c["name"].lower() for c in sbom["components"]}
    for req in _pyproject_fields().get("dependencies", []) or []:
        dep = _parse_requirement(req)[0]
        if dep not in names:
            print(f"error: dependency {dep} missing from the SBOM", file=sys.stderr)
            return 1
    # 2) the SBOM must describe the full closure, not the direct pins only:
    #    the runtime closure of this project resolves to well over a dozen
    #    transitive distributions; a handful means the environment was not
    #    resolved (the exact gap the re-audit flagged).
    if n_libs < 10:
        print(
            f"error: only {n_libs} libraries resolved - the enterprise SBOM "
            "must include transitive dependencies (install the package in a "
            "clean environment first)",
            file=sys.stderr,
        )
        return 1
    # 3) the dependency graph must exist and connect the app to its deps.
    fields = _pyproject_fields()
    app_ref = _purl(str(fields["name"]), str(fields["version"]))
    deps_for_app = next((d for d in sbom["dependencies"] if d["ref"] == app_ref), None)
    if deps_for_app is None or not deps_for_app.get("dependsOn"):
        print("error: dependency graph is missing or empty for the application", file=sys.stderr)
        return 1
    print(
        f"self-check OK: all pins present, {n_libs} libraries in the closure, "
        "dependency graph connected"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
