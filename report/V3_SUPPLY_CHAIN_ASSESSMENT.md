# V3 SUPPLY CHAIN ASSESSMENT — UAEG

| Field | Value |
|---|---|
| Date | 2026-12-13 (UTC) |
| Version / commit | v1.1.0 candidate (`c588f3f`/`c57a8eb`/`90d6d73`) |
| Verdict | **Internally verified end-to-end. Independent/reproducibility verification of the full closure per-install remains a documented improvement path (P3).** |

## 1. Dependency management

| Requirement | State | Evidence |
|---|---|---|
| Exact dependency locks | `mcp==1.30.0`, `starlette==1.3.1`, `uvicorn==0.44.0` (pyproject; security-pinned, rationale documented in-file) | pyproject.toml |
| Transitive verification | full closure resolved and recorded in the SBOM (33 libraries); licenses + content hashes + graph | `report/evidence/final-20261213/sbom_v3_sample.json` |
| Vulnerability scanning | pip-audit on the pinned set: **No known vulnerabilities found** (2026-12-13); CI runs it on every push | `…/pip_audit.txt`; ci.yml `deps-audit` job (required) |
| Tool version pinning | pip/setuptools/wheel pinned in install.sh (E-20, verified) | install.sh:~1815 |
| Immutable GitHub Actions SHAs | every `uses:` in ci.yml + release.yml is a full 40-hex SHA — now LOCKED by tests | `tests/test_unit_workflow_contract.py` |
| Immutable container digests | alpine:3.20@sha256:d9e8…, rockylinux:9@sha256:0330… — locked by tests | same |
| License review | MIT (project); dependency licenses recorded in the SBOM | SBOM sample |
| Update policy | dependency bumps are deliberate commits with rationale comments (audit-trail in pyproject) | pyproject.toml |

## 2. SBOM (CycloneDX 1.5 — complete)

- Generator: `release/make_sbom.py` (v2) resolves the ACTUAL installed
  environment, fails closed without it.
- Contents: 35 components (33 Python libraries + `uaeg` + `python`),
  resolved versions, PURLs, licenses, per-component content hashes,
  dependency graph (34 entries), build metadata.
- Completeness validated this round: all pins present, ≥10 libraries,
  graph present — AND enforced in CI (the `sbom` job validates the same
  properties on every push; the release workflow re-validates the
  committed SBOM against the signed manifest pin).
- The SBOM hash is pinned INSIDE the Ed25519-signed manifest (swapping
  the SBOM breaks the signature).

## 3. Build provenance (A6 — new this round)

A signed manifest alone is not build provenance. The release workflow
now generates GitHub artifact attestations (SLSA-aligned) for every
staged release artifact, binding each digest to: the repository, the
exact commit SHA, the workflow, and the runner build environment.
Verification (any user, offline):

    gh attestation verify <downloaded-file> --repo smahud/uaeg

Structural guarantees are locked by tests: SHA-pinned attestation
action, `id-token: write` permission, subject-path declared, trigger
only on `v*` tags, exact-SHA release gate in the path.

**Status: implemented and structurally verified; produces real
attestations at the next tagged release (the workflow runs on tag push
only).**

## 4. Release signing (Ed25519 trust architecture — preserved)

- 5-key public keyring committed (`uaeg-release-1..5.pub.pem`);
  verification accepts any committed key; key attribution
  (SHA-256 fingerprint) recorded in manifests (E-21).
- Manifest pins: source.git_sha (updater verifies staging HEAD),
  deterministic `git archive` source tarball + hash, SBOM hash, all
  script hashes + sizes.
- Key rotation/deprecation policy documented (docs/BOOTSTRAP.md);
  the two-release deprecation window remains a publisher process
  obligation (MITIGATED, E-21).
- Private keys: under owner custody, never requested, never in the
  repository (verified: only `.pub.pem` files exist).
- Unsigned v1.1.0 candidate dry-run: manifest/archive/SBOM/sidecars all
  build and verify; the staging directory was removed after evidence
  capture (signing is the owner's gate — V3_RELEASE_VERIFICATION §2).

## 5. Installer/update integrity

- Fresh installs: fetch + Ed25519-verify the manifest BEFORE any
  content is trusted; source archive hash+size verified before
  extraction; pre-v1.1.0 fallback path loudly degraded (verified in
  code + contract suite).
- Updater: signature-gated before execution; staged source verified
  against the manifest pins (script hashes + pinned git commit) before
  any mutation; lock acquired after verification, before mutation.
- The updater's `eval()` removed (N-11); `curl|tar` and reader failure
  paths hardened (N-4/N-5); rollback restore verifies the service
  actually stopped (N-3).
- Secrets: no token/key material in logs (contract T-11), 0600/0700
  permissions throughout (verified).

## 6. Residual (documented)

- P3: the transitive closure is recorded in the SBOM but not
  independently re-verified per-install (the installer installs the
  pinned direct set; pip resolves transitives from PyPI). Improvement
  path: ship a lockfile or vendor wheels into the release archive
  (v1.2.0 backlog).
- P3 (E-21): keyring deprecation-window enforcement is a process
  obligation, not code.
