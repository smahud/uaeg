# Stale-File Prune Locale Fix — Finding R1 (2026-12-16)

| Field | Value |
|---|---|
| Date | 2026-12-16 (UTC) |
| Component | `install.sh` (in-place deploy: stale-file prune); hardening also applied to `updater.sh` backup selection |
| Trigger | operator report on the production VPS (Debian 13, operator locale `id_ID.UTF-8`): `./install.sh update` (source v1.1.2 over installed v1.0.0) aborted mid-deploy with `comm: berkas 1/2 ada dalam keadaan tidak terurut` + `comm: input is not in sorted order`, then `WARNING: installation failed - rolling back` / `==> restored previous application files` — on a perfectly healthy host |
| Scope | the in-place deploy step only: no change to the trusted chain, the updater contract, the application code, the database or the configuration semantics |
| Status | **fixed with regression coverage** (`tests/test_os_support.sh` R1.a–e, 8 new checks; full upgrade-contract suite re-run green: 306 PASS / 0 FAIL; evidence: `report/evidence/r1_locale_prune_repro_2026-12-16.txt`) |

## 1. The finding

The `update` entrypoint fixed earlier on 2026-16 (U-2) worked up to the
deploy step, then the upgrade ate itself:

```
==> installing application to /opt/uaeg
comm: berkas 1 ada dalam keadaan tidak terurut
comm: berkas 2 ada dalam keadaan tidak terurut
comm: input is not in sorted order
WARNING: installation failed - rolling back to the previous working state
==> restored previous application files
```

No mutation survived (the rollback design did its job: app backup restored,
service restarted, keys/DB/config untouched). But the host could not be
upgraded **at all**, and the failure looked nondeterministic: the same
installer file worked on other machines.

## 2. Root cause — the collation mismatch chain (evidence E1–E5)

The stale-file prune (v1.1.0, audit 2026-12-12 S13 / 2026-12-13 F-01) needs
a set difference: files present in `$INSTALL_DIR` but absent from the new
source. It built both lists **byte-ordered** and then ran `comm` on them:

```bash
( cd "$STAGE_DIR"   && find . -type f ... | LC_ALL=C sort ) > "$LIST_DIR/keep"
( cd "$INSTALL_DIR" && find . -type f ...  | LC_ALL=C sort ) > "$LIST_DIR/have"
comm -13 "$LIST_DIR/keep" "$LIST_DIR/have" | while IFS= read -r stale; do
  rm -f "$INSTALL_DIR/$stale"
done
```

The chain that turned that into a production failure:

1. **E1** — `comm` does not compare bytes. The binary imports `strcoll()`
   from glibc: line comparison follows **the locale collating sequence of the
   `comm` process** — which, unpinned, is the operator's login locale
   (`id_ID.UTF-8` on that VPS; `nm -D $(which comm)` shows both `memcmp` and
   `strcoll`).
2. **E2** — when a line compares *less* than its predecessor under that
   collation, `comm` emits `file N is not in sorted order` +
   `input is not in sorted order` and **exits 1** (reproduced under `LC_ALL=C`
   with a deliberately unsorted input: rc=1, both messages).
3. **E4** — why byte-sorted lists look *unsorted* to a collating `comm`:
   under every non-C UTF-8 locale (Indonesian included) **case is a secondary
   key**, so `./docs/INSTALL.md` sorts BEFORE `./README.md` collated, while
   bytewise `./README.md` (0x52) < `./docs/` (0x64). A UAEG tree with
   `README.md` + `docs/` + `LICENSE` + `src/` guarantees the disagreement;
   `comm` diagnoses both files as unsorted — matching the two localized
   "berkas 1/2" messages, with the third (generic) message left
   untranslated in that locale's catalog.
4. **E3** — the prune runs under `set -euo pipefail` (line 46): `comm`'s
   exit 1 propagates through the `| while` pipeline → the script aborts →
   the `trap rollback EXIT` fires → "installation failed - rolling back" on a
   healthy host, exactly the operator transcript.
5. **E5** — masked by locale luck: CI containers and many VPS sessions run
   under `C`/`C.UTF-8` (codepoint order == byte order), where the bug is
   invisible. It only bites operators with a linguistic UTF-8 login locale
   (id_ID, en_US, ...). That is why the same file "worked elsewhere".

## 3. The fix

### `install.sh` — collation-proof set difference (the deploy step)

```bash
# fail-closed first: an empty keep list would mark EVERY installed file
# stale; a broken/empty source checkout must never prune the live install.
if [[ ! -s "$LIST_DIR/keep" ]]; then die "internal error: the staged source
file list is empty - refusing to prune ..." fi
STALE_LIST="$LIST_DIR/stale"
if command -v awk >/dev/null 2>&1; then
  awk 'FILENAME == ARGV[1] { seen[$0] = 1; next } !($0 in seen)' \
    "$LIST_DIR/keep" "$LIST_DIR/have" > "$STALE_LIST"     # no sorted-input
                                                          # requirement,
                                                          # no collation
else
  LC_ALL=C sort -o "$LIST_DIR/keep" "$LIST_DIR/keep"      # awk-less hosts:
  LC_ALL=C sort -o "$LIST_DIR/have" "$LIST_DIR/have"      # re-sort AND pin
  LC_ALL=C comm -13 "$LIST_DIR/keep" "$LIST_DIR/have" > "$STALE_LIST"
fi
while IFS= read -r stale; do rm -f "$INSTALL_DIR/$stale"; done < "$STALE_LIST"
```

Three properties, by construction:

- **No collation dependency**: the awk hash-based difference (mawk/busybox
  awk compatible — `FILENAME`, `ARGV`, associative `in`, no extensions)
  needs neither sorted input nor any locale; an operator locale can never
  re-enter through it.
- **Belt and braces**: the awk-less fallback pins `LC_ALL=C` on `sort` AND
  `comm` — byte collation == byte sort == safe, on any host.
- **Fail-closed guard**: an empty `keep` list (broken checkout, empty tar
  stage) previously would have pruned the ENTIRE installation; now the
  deploy dies loudly before deleting anything.

The stale loop also moved from `cmd | while` to `while ... done < file`, so
no pipe is involved at all — removing the pipefail escalation surface
independently of the tool used.

### `updater.sh` — same class, latent sites pinned

The backup-selection pipelines (`sort -r | tail -n +…`, `sort -r | sed -n 1p`,
latest-complete-backup scan) sort `upgrade-*` directory names. Pure digits
and dashes are collation-stable in practice, but the sites are now
`LC_ALL=C`-pinned anyway: a non-C operator locale must never re-enter the
trusted chain through ANY collation-sensitive command. The
`S8`-style static guarantee (below) now enforces this across all four shell
entrypoints (`install.sh`, `updater.sh`, `upgrade.sh`, `uninstall.sh`):
every `comm`/`join`/`uniq`/`sort` site is pinned — or absent.

## 4. Regression coverage (tests)

| Layer | What it locks |
|---|---|
| `tests/test_os_support.sh` **R1.a** (static) | the extracted prune block uses awk, its only `comm` is `LC_ALL=C`-pinned, and the empty-keep fail-closed guard exists |
| **R1.b** (static) | no unpinned `comm`/`join`/`uniq`/`sort` in any shell entrypoint (regression detector for the whole class) |
| **R1.c** (functional) | a hostile-`comm` shim reproducing the exact production behavior (both localized diagnostics + generic message + exit 1): the OLD one-liner dies under it (negative control — proves the detector detects), the shipped v1.1.3 block survives and prunes exactly the stale set |
| **R1.d** (functional) | the awk-less fallback on a PATH with only bash/sort/comm/rm: correct difference via `LC_ALL=C comm` |
| **R1.e** (functional) | empty `keep` list → refuses to prune, die exit 9 (fail-closed) |
| `tests/test_upgrade_contract.sh` | the heavyweight end-to-end suite re-run on the fix: **306 PASS / 0 FAIL** (in-place deploys, `--repair`, `update`, guards, rollback); its `tree_hash` and backup pickers are now `LC_ALL=C`-pinned too, so the suite itself is locale-proof for operators who run it from a non-C login |

Evidence chain (reproducible without the id_ID locale installed):
`report/evidence/r1_locale_prune_repro_2026-12-16.txt` (E1–E5, generated by
`scripts/repro_r1_locale_prune.sh` — hostile-comm simulation replaces the
unavailable locale data), plus the **end-to-end VPS-scenario proof**
(`scripts/prove_vps_scenario.sh`, evidence
`report/evidence/vps_scenario_proof_2026-12-16.txt`): a real isolated
installation (real venv, real data) is built at v1.0.0, then

- **PA** — `install.sh update` from the v1.1.2 tree (commit `6e39ee6`,
  exactly what GitHub main served) under the id_ID.UTF-8-collation emulator
  reproduces the operator transcript **line for line** (rc=1, the three
  `comm` diagnostics, `installation failed - rolling back`, `restored
  previous application files`, `uaeg version` → 1.0.0, zero data loss);
- **PB** — the same v1.1.2 update under the C locale succeeds (the
  operator's immediate workaround: `sudo LC_ALL=C ./install.sh update`);
- **PC** — the same update from the fixed v1.1.3 tree under the SAME
  hostile locale succeeds (rc=0, version 1.1.3, keys/DB/config preserved,
  zero comm diagnostics).

All 23 checks pass.

## 5. Operator runbook (the exact VPS recovery)

```bash
cd ~/uaeg
git pull origin main            # the checkout now carries the v1.1.3 fix
sudo bash install.sh update     # same guarded in-place flow, data preserved
uaeg version                    # -> 1.1.3
uaeg update --check             # the update path is healthy again
```

To merely CONFIRM the old diagnosis (no upgrade needed):
`sudo LC_ALL=C bash install.sh update` succeeds on the affected pre-v1.1.3
installer — pinning the locale for one run proves the locale was the trigger.

## 6. Version

`1.1.2` → `1.1.3` (pyproject.toml, `__version__`, installer pin, README —
the invariant pinned by `tests/test_e2e_hardening.py::test_version_metadata_consistency`).
Docs: new Troubleshooting section 15 + symptom-table row
(`docs/TROUBLESHOOTING.md`).
