# V3 RELEASE VERIFICATION — UAEG v1.1.0

| Field | Value |
|---|---|
| Date | 2026-12-13 (UTC) |
| Candidate | v1.1.0 — code state commits `c588f3f` / `c57a8eb` / `90d6d73` on `main` (+ the reports commit; see §5) |
| Unsigned candidate dry-run | **VERIFIED** (all pins, hashes and interfaces checked) — `report/evidence/final-20261213/release_candidate_dryrun.txt` |
| Signing | **BLOCKED — owner's Ed25519 private key required** (never requested; not in the repository) |
| Publication | **BLOCKED — requires signed artifacts, green exact-SHA CI, and explicit owner release approval** |

## 1. Candidate artifact set (what the release will contain)

| Artifact | Producer | Status |
|---|---|---|
| `install.sh` (+`.sha256`) | repo, hash pinned in the signed manifest | ready |
| `upgrade.sh` (+`.sha256`) | repo, hash pinned | ready |
| `uaeg-updater-1.1.0.sh` (+`.sha256`) | repo (versioned name), hash pinned | ready |
| `uaeg-manifest.json` (+`.sig`) | `release/make_release.py --key <owner key>` | manifest VERIFIED unsigned; **signature BLOCKED** |
| `uaeg-1.1.0.tar.gz` (+`.sha256`) | deterministic `git archive` of the pinned commit | verified in the dry-run (hash matches the manifest pin) |
| `uaeg-sbom.cdx.json` (+`.sha256`) | `release/make_sbom.py` (35 components / 33 libraries / graph) | verified; hash pinned inside the manifest |
| build-provenance attestations | release.yml (A6) | produced automatically at tag time |
| changelog / install / upgrade / rollback / security / limitations docs | docs/ + report/ (committed) | ready |

## 2. Exact owner signing + publication procedure (BLOCKED until executed)

Run from a clean checkout of the FINAL candidate commit (the code
state; if only documentation commits followed, tag the code-state
commit or re-run make_release at the final commit — the manifest pins
whatever `git rev-parse HEAD` returns at signing time):

```bash
git clone https://github.com/smahud/uaeg && cd uaeg
git checkout <final-candidate-sha>
python3 release/make_sbom.py --out uaeg-sbom.cdx.json
python3 release/make_release.py --key /path/to/uaeg-release-<N>.key
# verify locally before pushing:
python3 release/verify_release.py
git add release/manifests/v1.1.0 && git commit -m "release: v1.1.0 signed manifest"
git tag -a v1.1.0 && git push origin main --tags
```

The release workflow then enforces (fail-closed, per release.yml):
the tagged tree ships all documented scripts and the full 5-key
keyring; the exact-SHA release gate (all 12 required CI jobs successful
on the exact tagged SHA — missing/failed/cancelled/in-progress/stale
runs are rejected, unit-tested negative matrix); install.sh's version
pin matches the tag; the manifest signature + asset integrity verify;
the manifest pins the tag's commit; the pinned SBOM matches; the
source archive matches; attestations are generated for every artifact;
all documented assets exist on the published release.

Verification from a clean machine (documented for users):

```bash
curl -fsSLO https://github.com/smahud/uaeg/releases/latest/download/install.sh
curl -fsSLO https://github.com/smahud/uaeg/releases/latest/download/install.sh.sha256
sha256sum -c install.sh.sha256
gh attestation verify install.sh --repo smahud/uaeg
```

## 3. Clean-environment verification performed THIS round (unsigned path)

- Manifest built from the committed tree: version 1.1.0, source.git_sha
  == HEAD (verified byte-identical), deterministic archive hash ==
  manifest pin (verified), SBOM hash == manifest pin (verified),
  updater interface 1 == bootstrap-supported interface.
- `verify_release.py`'s checks that do not require a signature were
  executed implicitly by the dry-run field-by-field verification; the
  signature check correctly REQUIRES the owner's key (fail-closed).
- The unsigned staging directory was REMOVED after evidence capture:
  the repository never ships an unsigned manifest that could be
  mistaken for a release.

## 4. Upgrade path from v1.0.0 (verified in CI-class environments)

`upgrade.sh` (the permanent operator bootstrap) → verifies the v1.1.0
manifest signature → updater stages the pinned source (clone HEAD ==
pinned SHA) → backup with completeness marker → verified install with
VERSION-checking smoke (N-1) → keys/DB/TLS/config preserved →
auto-rollback on any failed check. The full chain is exercised by the
291-check contract suite, including the upgrade-from-older-versions
matrix (T-56: v0.x sources → v1.1.0). The REAL v1.0.0→v1.1.0 leg on a
production-like VPS is part of platform acceptance (BLOCKED — see
V3_PLATFORM_ACCEPTANCE §3 step 17).

## 5. Remaining blockers (exact)

| # | Blocker | Owner action |
|---|---|---|
| 1 | no authorized signature | sign per §2 (private key custody stays with the owner) |
| 2 | no official release approval | explicit approval (release = publication; the mandate requires it) |
| 3 | external acceptance gates open (pentest, VPS acceptance, soak, infra DR) | close per the respective V3 reports — the release decision (V3_PRODUCTION_GO_NO_GO) lists the current state |

**Never publish unverified artifacts: no tag, no GitHub release and no
manifest was created by this session.**
