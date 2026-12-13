# RELEASE VERIFICATION — UAEG v1.1.0

| Field | Value |
|---|---|
| Date | 2026-12-13 (UTC) |
| Repository | https://github.com/smahud/uaeg |
| Target release | v1.1.0 (version already at 1.1.0 in `pyproject.toml` / `src/uaeg/__init__.py`) |
| Status | **ARTIFACTS PREPARED & REPRODUCIBLE — PUBLICATION BLOCKED AT THE SIGNING GATE** |

## 1. What is prepared and verified (this session)

| Artifact | Producer | Verified |
|---|---|---|
| Complete CycloneDX 1.5 SBOM (33 libraries + app + python; resolved versions, licenses, content hashes, dependency graph) | `release/make_sbom.py` v2 | YES — dry-run executed; self-check OK; sample archived at `report/evidence/enterprise-20261213/sbom_v2_sample.json` (sha256 `5bceae5e…`) |
| Deterministic source archive (`uaeg-1.1.0.tar.gz`, git archive of HEAD) | `release/make_release.py` | YES — dry-run produced the archive (sha256 `6930557c…`) |
| Manifest with full pinning: updater + install.sh/upgrade.sh hashes + **source.git_sha + source.archive + sbom.sha256** | `release/make_release.py` | YES — dry-run manifest verified field-by-field (git_sha `32a33fd0…`) |
| Release workflow (exact-SHA CI gate, manifest verification, source-archive + SBOM assets, asset smoke-check) | `.github/workflows/release.yml` | UPDATED for the new asset set; runs on `v*` tag push |
| Release gate verifier (12 required jobs, authoritative latest-run semantics) | `release/verify_release_gate.py` | unit-tested incl. negative matrix; job name updated for the new SBOM job |

The unsigned staging directory from the dry run was **removed** after evidence capture: an unsigned manifest must never be committed as if releasable.

## 2. The signing gate (BLOCKED — exact operator action required)

The Ed25519 **private** signing key is not available in this session (by design it never enters the repository). Publication of v1.1.0 requires the operator to run, on their signing machine:

```bash
git clone https://github.com/smahud/uaeg && cd uaeg
git checkout <the release commit on main>
python3 -m pip install -e .
python3 release/make_sbom.py --out uaeg-sbom.cdx.json
python3 release/make_release.py --key /path/to/uaeg-release-5.key --sbom uaeg-sbom.cdx.json
# -> commit release/manifests/v1.1.0/ (manifest + .sig + archive + SBOM)
git tag v1.1.0 <THE EXACT PINNED COMMIT - make_release prints it>
git push origin main --tags
```

`make_release.py` self-verifies the signature against the committed public keyring and prints the pinned commit; the release workflow then re-verifies everything (exact-SHA CI gate, manifest signature, archive + SBOM hashes, tag == pinned commit) before `gh release create` publishes the asset set.

## 3. Pre-publication gate checklist (state at the time of writing)

| Requirement | Status |
|---|---|
| Full CI workflow green on the exact release SHA | **VERIFIED** on the remediation SHA `2ecdc46`: run 49084335649, 12/12 required jobs success (https://github.com/smahud/uaeg/actions/runs/49084335649); the release tag commit re-verifies through the exact-SHA gate at publication time |
| Authoritative latest-run semantics | implemented + negative-tested |
| All required artifacts present (installer suite, manifest+sig, source archive, SBOM+sidecars) | producers verified; publication by workflow |
| Checksums + manifest signature verified | enforced by `release/verify_release.py` + the new P1-1 step |
| SBOM complete (full closure, graph, pinned in manifest) | YES (33 libraries resolved incl. cryptography via pyjwt[crypto]) |
| Security blockers closed | code-level: YES; independent pentest BLOCKED (see below) |
| Acceptance tests (real VPS) | BLOCKED |
| Soak (14 d) | BLOCKED |
| Operator release approval | **NOT YET GIVEN** — required |

## 4. Release decision

**NO-GO for publication today.** Engineering content is complete and reproducible; publication waits on (a) the operator's signing action (§2), and per the master program's gates, (b) the external validation blockers (independent pentest, real-VPS acceptance, 14-day soak) and (c) explicit operator release approval. The operator may accept a CONDITIONALLY READY posture for a staging-profile deployment at their discretion — see `PRODUCTION_READINESS_DECISION.md`.
