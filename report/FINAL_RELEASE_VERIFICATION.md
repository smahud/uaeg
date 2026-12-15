# FINAL RELEASE VERIFICATION — UAEG v1.1.0

| Field | Value |
|---|---|
| Date | 2026-12-14 (UTC); delivery record updated 2026-12-15 |
| Candidate definition | the tip of `main` after the closure pull request merges; the exact SHA is captured and verified mechanically at signing time (`release/make_release.py` pins `git rev-parse HEAD` into the manifest) and again at tag time (`release/verify_release_gate.py` accepts only a completed, successful CI run on that exact SHA — never an older success over a newer failure) |
| Code state inherited from the V3 round | `5d3728224024d52ecfe4deefe1dcbc21e959314e` (CI run 49111111823, 12/12, API-verified) |
| Merged closure state (2026-12-15) | PR #3 MERGED at `a1a7df70473b4776bfeeeacae69ae69f5cbb6281` (post-merge CI run #60, `49497530685`, 12/12, API-verified); plus the 2026-12-15 residual harness closure (A1–A7) delivered on top — [FINAL_RESIDUAL_CLOSURE_2026-12-15.md](FINAL_RESIDUAL_CLOSURE_2026-12-15.md) |
| Closure delta | soak-harness fixes + tests (S1–S6, F1–F7, A1–A7), CI wiring for them, documentation synchronization, closure reports — zero product-code changes |
| Prior unsigned dry-run | report/evidence/final-20261213/release_candidate_dryrun.txt (verified at the V3 candidate; re-run at the final candidate during signing) |
| Signing | **BLOCKED — owner's Ed25519 private key exclusively** (never requested; never stored in this repository) |
| Publication | **BLOCKED — requires the closed gates + explicit owner release approval** |

## 1. Precondition (new, mandatory): the tag-creation rule

Finding G-1 (FINAL_PRODUCTION_AUDIT.md §3): the `protect-release-tags`
ruleset currently restricts only `deletion` and `non_fast_forward` —
tag CREATION is not restricted, and the V3 audit's "admin-only
create/delete" claim was wrong. This must be closed by the owner BEFORE
the `v1.1.0` tag is created (OWNER_ACTION_LIST.md #2, exact payload
provided there). Until then, no tag may be pushed.

## 2. Exact owner signing procedure (BLOCKED until executed)

Run from a clean checkout of the FINAL candidate (the merged `main`
tip; if only documentation commits follow, re-run at the final commit —
the manifest pins whatever `git rev-parse HEAD` returns):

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

The release workflow then enforces fail-closed (release.yml): the
tagged tree ships all documented scripts and the full 5-key keyring;
the exact-SHA release gate verifies a completed, successful CI run with
every required job present and green on the exact tagged SHA (negative
matrix unit-tested in tests/test_unit_release_gate.py);
`install.sh`'s version pin matches the tag; the manifest signature and
every asset hash verify; the manifest pins the tag's commit; the pinned
SBOM and deterministic source archive match their pins; build-provenance
attestations are generated for every artifact; all documented assets
exist on the published release.

## 3. Verification from a clean machine (documented for users)

```bash
curl -fsSLO https://github.com/smahud/uaeg/releases/latest/download/install.sh
curl -fsSLO https://github.com/smahud/uaeg/releases/latest/download/install.sh.sha256
sha256sum -c install.sh.sha256
gh attestation verify install.sh --repo smahud/uaeg
```

Anyone can audit a checkout at any time with
`python3 release/verify_release.py`.

## 4. Upgrade path from v1.0.0 (CI-class evidence; the real leg is platform acceptance)

`upgrade.sh` (the permanent, downloaded-once bootstrap) → Ed25519-verifies
the v1.1.0 manifest → updater stages the pinned source (clone HEAD ==
pinned SHA) → backup with completeness marker → verified install with
VERSION-checking smoke (N-1) → keys/DB/TLS/config preserved → automatic
rollback on any failed check. The full chain is exercised by the
291-check contract suite including the v0.x→v1.1.0 matrix (T-56). The
REAL v1.0.0→v1.1.0 leg on the disposable Debian 13 VPS is step 17 of
the platform acceptance sequence (OWNER_ACTION_LIST.md #3) and is not
claimed anywhere as done.

Operator commands: `sudo bash upgrade.sh` (or `uaeg update`), status
via `uaeg update --check`.

## 5. Rollback instructions

- From an upgrade: `sudo bash install.sh --rollback` (or
  `uaeg rollback [--backup ID]`) — restores the latest verified upgrade
  backup after verifying the service is actually stopped (N-3).
- Contract coverage: the 291-check suite's rollback legs, including the
  pre-restore stop-verification and the v1.1.0→v1.0.0 downgrade path.

## 6. Uninstall instructions

`uninstall.sh` (normal: code only; `--purge`: documented full removal).
Purge scope covers both the default and custom data-dir upgrade caches
(N-8) and never touches unrelated VPS resources; verified by the
contract suite. The disposable acceptance VPS is the only host where
purge is exercised destructively (platform acceptance step: uninstall +
purge + unrelated-resource check).

## 7. Delivery record for this closure round

Delivered through the repository's PR flow (the mandated protected-branch
workflow — direct pushes to `main` are rejected by branch protection with
`enforce_admins`, which is the owner's own governance):

- Pull request: https://github.com/smahud/uaeg/pull/3
  (`release/v1.1.0-closure` → `main`; delete the branch after merging so
  only `main` remains).
- Closure series: `6832e09` (soak fixes + tests + CI wiring) →
  `766109b` (documentation sync) → `2a04129` (final closure reports) →
  `9feb177` (delivery evidence) → `e7f1f63` (F1–F7 follow-up harness
  fixes) → `923f26d` (CI-proof harness on freshly booted hosts).
- Authoritative CI on the closure code state `2a04129`: run
  https://github.com/smahud/uaeg/actions/runs/49148063387 — completed,
  **success, all 12 required contexts** (Test 3.11/3.12/3.13, os-support,
  ShellCheck, ruff, pip-audit, gitleaks, SBOM, pre-commit,
  upgrade-contract, installer smoke — the per-job record was queried via
  the Actions API on 2026-12-14). gitleaks is thereby verified remotely
  for the closure tree, closing the one gate the local environment
  cannot run.
- **MERGED 2026-12-15**: the owner merged PR #3 at 2026-12-15T08:27:29Z
  (merge commit `a1a7df70473b4776bfeeeacae69ae69f5cbb6281`), resolving
  the G-2 single-approver deadlock; the post-merge run on `main` is run
  #60 (`https://github.com/smahud/uaeg/actions/runs/49497530685`) —
  completed, **success, 12/12 required jobs** (API-verified 2026-12-15) —
  which is the authoritative evidence for the merged tree.
- 2026-12-15 residual closure: the seven follow-up findings (A1–A7)
  documented in
  [FINAL_RESIDUAL_CLOSURE_2026-12-15.md](FINAL_RESIDUAL_CLOSURE_2026-12-15.md)
  were closed on top of the merged tree and delivered through the same
  PR flow; the workflow runs for that series (PR head and post-merge)
  are its delivery evidence, and the exact-SHA release gate re-verifies
  whatever SHA is finally tagged.
- No tag, no release and no manifest is created by these sessions; the
  `protect-release-tags` ruleset now additionally restricts tag CREATION
  (repository-admin bypass only) since 2026-12-15.
