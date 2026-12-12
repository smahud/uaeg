# UAEG Comprehensive Audit & Multi-OS Support — 2026-12-12

**Scope:** full end-to-end audit of `smahud/uaeg` @ v1.0.0 (commit `5bb8bb8`) —
every shell entrypoint (`install.sh`, `updater.sh`, `upgrade.sh`,
`uninstall.sh`), the complete Python application (`src/uaeg/**`), the test
suite (`tests/**`), CI/release workflows and all documentation — followed by
the implementation of the v1.1.0 multi-OS support release (Debian/RHEL/Alpine
families + Windows preparation) and the audit fixes below.

**Result:** v1.0.0 is an unusually disciplined codebase (fail-closed config
guards, signed upgrade chain, honest reporting), but the audit found
**7 HIGH findings** (including one data-loss class in the rollback path and
one argument-dropping bug that could turn read-only requests into mutating
operations), ~30 MEDIUM and ~40 LOW findings. All HIGH findings, the
data-safety-relevant MEDIUMs and the portability blockers were **fixed in
this release**; the remaining findings are catalogued here with
recommendations.

**Verification:** 291/291 upgrade-contract checks pass, the full Python test
suite passes (including 9 new v1.1.0 regression tests and 57 new OS-support
checks), `bash -n` + `shellcheck -S warning` are clean on all four shell
entrypoints.

---

## 1. What UAEG is (end-to-end understanding)

UAEG is a self-hosted gateway that lets a cloud-hosted AI agent execute real
shell commands on a remote Linux server over MCP (Streamable HTTP) and HTTPS —
no SSH, no agent runtime on the server, no external control plane.

**One process, two listeners, one SQLite database:**

```
Hosted AI agent                Operator (browser)
  MCP client                     dashboard user
  HTTPS :3902/mcp                 HTTP(S) :3903
  Bearer uaeg_... key             password login + session
        \                         /
   app.py (FastMCP)     dashboard.py (Starlette)
   auth.py ─ per-request key resolve + instant revocation
        \                 /
         runtime.py (shared state)
   executor/runner.py  — synchronous shell_exec (capped output, timeouts)
   executor/jobs.py    — background jobs via detached _jobwrap shim,
                          optionally in systemd-run transient scopes
   executor/pty.py     — interactive PTY sessions (ring buffer + seq cursors)
   db.py               — SQLite WAL store: keys, jobs, sessions, exec_logs
```

**The trust model:** an authenticated agent has full root; restricted paths
are advisory; the dashboard is password-protected (scrypt + server-side
sessions, CSRF, per-IP lockout) and a public bind requires password + TLS
(fail-closed at serve time).

**The upgrade architecture (contract U-1..U-16, docs/BOOTSTRAP.md):**
the operator keeps ONE stable file (`install.sh` or `upgrade.sh`) that
embeds the trusted Ed25519 keyring; every upgrade resolves a release,
downloads its signed manifest, verifies the signature, then downloads and
sha256-verifies the versioned updater which performs detect → backup
(consistent SQLite snapshot + config + app) → staged install →
zero-data-loss verification → automatic rollback on any failure. Fresh
installs and every future upgrade run the same file.

**Data at rest:** agent keys (SHA-256 verifiers only), jobs, sessions and the
redacted audit trail live in `/var/lib/uaeg/uaeg.db`; TLS material in
`/var/lib/uaeg/tls/`; the dashboard password hash in
`/var/lib/uaeg/dashboard-pass.json`; configuration in `/etc/uaeg/config.json`;
upgrade backups under `/var/backups/uaeg/upgrade-*`.

---

## 2. Audit findings — summary matrix

Findings are numbered `[C*]` (Python core), `[E*]` (executor/dashboard),
`[S*]` (shell/release/CI), `[T*]` (tests/docs). Status reflects this release.

| # | Severity | Area | One-line summary | Status in v1.1.0 |
|---|----------|------|------------------|------------------|
| S1 | **HIGH** | all 4 shell scripts | sudo/systemd-run re-execs dropped ALL arguments after parsing — `install.sh --check` as non-root re-ran as a bare **mutating** default install; `--purge`, `--version`, custom dirs were silently lost | **FIXED** (`ORIGINAL_ARGS` captured before parsing; contract-suite verified) |
| S2 | **HIGH** | updater.sh restore_backup | `rm -rf $DATA_DIR` **before** the restore copy — a failed copy (ENOSPC), SIGKILL or power loss destroyed the live keys/TLS/password data | **FIXED** (rename-aside + recover-on-failure + leftover detection) |
| S3 | HIGH (supply chain) | install.sh standalone fetch | fresh-install source tarball downloaded unsigned (TLS-to-GitHub only); manifest never covers the source tree | **documented + recommended** (needs manifest schema change; kept out of this release) |
| S7 | MEDIUM→HIGH over time | updater.sh | successful-upgrade backups had app/ deleted → every later manual `--rollback` restored OLD data under the NEW app (version-skew incident class), with no post-restore verification | **FIXED** (newest backup retains the matched app pair; prune keeps app only in the newest; rollback verifies version/DB/service + skew warning) |
| C1 | HIGH | db.py | SQLite `-wal`/`-shm` sidecars (full key material, redacted history) created world-readable under the default umask; data dir not hardened | **FIXED** (restrictive umask at connect, chmod of sidecars at init/close, 0700 data dir, `UMask=0027` in the unit) |
| C2 | HIGH | containment.py | CLI revocation signalled stale PIDs from a previous boot — could SIGKILL an unrelated (possibly root) process group after a reboot | **FIXED** (boot-time guard: rows predating the current boot are reconciled without signals) |
| E1 | HIGH | dashboard.py | legacy (no-password) mode skipped Origin checks entirely — cross-site form/fetch attacks (revoke/rotate keys, kill sessions) and DNS rebinding against the private bind | **FIXED** (unsafe methods reject disallowed Origins in legacy mode; non-browser clients unchanged; regression-tested) |
| S8 | MEDIUM | install.sh/updater.sh | `sort -V` version guard — GNU-only; on BusyBox (Alpine) it silently **disables the downgrade guard** | **FIXED** (pure-bash prerelease-aware comparator + portable highest-tag picker; OS-suite tested) |
| S13 | MEDIUM | install.sh deploy | tar-overlay left stale files from older versions importable in `/opt/uaeg` | **FIXED** (staged deploy + prune of files absent from the new source; venv preserved) |
| S6 | MEDIUM | updater.sh/uninstall.sh | value-taking options without a missing-value guard → raw unbound-variable death | **FIXED** (`need_value` ported to both) |
| S4 | MEDIUM | upgrade.sh | documented `--rollback [ID]` was broken (ID never forwarded) | **FIXED** |
| S5 | MEDIUM | updater.sh | `--main` silently ignored when invoked via the bootstrap | **FIXED** (explicit operator flags now win over bootstrap env) |
| S10 | MEDIUM | updater.sh | disk-space guard under-estimated (~1.2x, one filesystem) — ENOSPC mid-upgrade is exactly the S2 trigger | **FIXED** (per-filesystem checks: backup root, install dir, /tmp) |
| S11 | MEDIUM | install.sh/updater.sh | no concurrency lock — two parallel upgrades interleaved backups and fought over the venv | **FIXED** (flock; updater passes the lock to the installer via `UAEG_UPGRADE_LOCK_HELD`) |
| S12 | MEDIUM | install.sh | untrapped SIGTERM skipped the EXIT-trap rollback (bash does not run EXIT traps on bare TERM) | **FIXED** (INT/TERM traps exit through the rollback path) |
| S22 | MEDIUM | traps (upgrade.sh, install.sh bootstrap) | signal handlers ran cleanup but did not exit — script resumed with the workspace deleted | **FIXED** (handlers exit) |
| S15 | MEDIUM | uninstall.sh | `--purge` left the secret-bearing backups (`/var/backups/uaeg` holds full key-DB copies) and the cached updater | **FIXED** (purge removes them; otherwise prints exactly what is kept) |
| S14 | MEDIUM | updater.sh | operator-controlled paths interpolated into `python3 -c` (injection-shaped; breaks on quotes) | **FIXED** (argv passing) |
| S24 | LOW | updater.sh | sqlite URI built by f-string — broken for data dirs containing `?`/`#` | **FIXED** (`Path.as_uri()`) |
| S25 | LOW | install.sh | standalone-install staging tree leaked in `/tmp` on failure | **FIXED** (EXIT-trap cleanup) |
| S27 | LOW | contract suite | rollback cache re-executed without re-verification (root-owned, service runs as root) | documented (accepted; agent already has root by design) |
| C5 | MEDIUM | cli.py | `uaeg jobs output <id>` joined unvalidated ids into a path — arbitrary file read as root | **FIXED** (job_id must resolve in the DB) |
| C6 | MEDIUM | server.py | openssl generation had no timeout and no missing-binary handling (crashes on minimal Alpine) | **FIXED** (60 s bound + actionable ConfigError) |
| C8 | MEDIUM | config.py | `exec.shell` never validated — first breakage on bash-less distributions | **FIXED** (validate() warning; installer installs bash on Alpine) |
| C20 | LOW | runtime.py | `exec_user()` fallback crashed on hosts without `os.getuid` | **FIXED** (hasattr guard) |
| C9/C10 | MEDIUM | cli.py doctor | doctor hard-failed on non-systemd hosts; status/doctor always probed HTTPS in dev-HTTP mode | partially addressed via init-system abstraction; full doctor port is **recommended follow-up** |
| S19/T1 | MEDIUM | ci.yml | `tests/test_unit_regression_v042.py` (18 tests incl. the only uninstall check) was never run in CI | **FIXED** (glob `tests/test_unit_*.py` + installer CLI contract) |
| S20/T13 | MEDIUM | ci/release | no shellcheck, ubuntu-only runners, release job lacks a test gate, keys 3–5 not pre-checked | **partial** (os-support container matrix added: alpine + rockylinux; shellcheck gate recommended follow-up) |
| T2–T8 | MEDIUM | tests | network-dependent e2e pin, vacuous mirror-tests, race-prone sleeps, leaked release server in the trap, brittle count-coupled assertions | catalogued; harness kept as-is this release except the patch updates needed for v1.1.0 |
| C3/C4/C7 | MEDIUM | server/db/auth | sync SQLite on the event loop (10 s stalls possible); `UAEG_DEV_INSECURE_HTTP` downgrades a public dashboard to HTTP; no size caps on tool `command`/`env` | **recommended follow-ups** (behavior-preserving changes need their own release) |
| C12–C28 | LOW | core | tmp-file races, duplicate-Authorization identity confusion, legacy `key_id=None` visibility, unclamped CLI limits, dead code, ANSI escapes stored in previews, redaction false positives, private-API reliance, etc. | catalogued below |
| E2–E11 | MEDIUM/LOW | executor/dashboard | PTY backlog append-before-cap, cross-thread ring-buffer race, session-open leak on DB failure, unbounded `waitpid`, SIGWINCH to the wrong pgroup, systemd-run probe on the event loop, job-artifact growth, within-boot PID recycling, chunk-boundary UTF-8 corruption, per-keystroke commits | catalogued; executor hardening is the recommended next sprint (none can lose keys) |

Full finding detail with file:line evidence and suggested fixes is preserved
in the working audit notes; the sections below describe the fixes that
SHIPPED and the recommended order for the rest.

---

## 3. Data-safety analysis (the operator's key question)

**Does any upgrade path risk existing keys?** Verified for the normal path:
the updater never deletes `/var/lib/uaeg` or `/etc/uaeg` on success; the
in-place installer only `mkdir -p`s data dirs and rewrites config through
load→save with operator values preserved; TLS is only regenerated when the
files are missing or TLS flags are explicitly given; the zero-data-loss
verification proves key sets identical, DB `quick_check`, counts
non-decreasing, effective config unchanged and the dashboard password
intact — all enforced by the CI contract suite (T-05, T-13, T-21...).

The residual risks found by this audit were all in the FAILURE path:

1. **S2** — rm-before-restore destroyed data when the restore copy failed
   (ENOSPC/SIGKILL/power-loss window). Fixed: the live directory is now
   renamed aside atomically, the copy is made, and only a verified copy
   removes the aside; on failure the pre-restore state is moved back;
   interrupted restores (aside dirs left behind) are detected and reported
   on the next run.
2. **S7** — manual `--rollback` after a SUCCESSFUL upgrade restored old data
   under the new app with no verification. Fixed: the newest backup now
   retains its matched application copy (a full restore pair); the manual
   rollback path verifies version, DB integrity and service state, and
   warns loudly on any skew.
3. **S1** — argument loss at the sudo re-exec could turn a read-only
   `--check` into a default upgrade. Fixed in all four entrypoints and now
   contract-tested (the F4 harness was extended by the OS-support suite).
4. **S15** — `uninstall --purge` silently kept full key-DB copies in the
   backups. Fixed: purge removes backups + cache; non-purge prints exactly
   where secrets remain.

---

## 4. What v1.1.0 implements (multi-OS support)

**One installer, auto-detecting three Linux families**
([docs/OS_SUPPORT.md](../docs/OS_SUPPORT.md)):

- **Detection** — `detect_os()` maps `/etc/os-release` `ID` (then `ID_LIKE`
  ancestry) to `debian` / `rhel` / `alpine`. Unknown families keep the
  interactive confirmation; Windows (Git Bash/MSYS/Cygwin) and macOS are
  refused with actionable messages.
- **Dependencies** — `pkg_refresh()`/`pkg_install()` are the only package
  invocation points: apt-get / dnf (yum fallback) / apk. Base set per family
  (python, venv/pip, openssl, curl, git, iproute2; bash on Alpine).
- **Python selection** — `select_python3()` finds a >= 3.11 interpreter
  (system, then `python3.13/3.12/3.11`), installing RHEL AppStreams
  automatically when the default is 3.6/3.9. The venv is built with the
  selected interpreter and never rebuilt on upgrades.
- **Service management** — an init-system abstraction (systemd **or**
  OpenRC): unit generation for both, start/stop/restart/status/enable
  helpers, journal-or-file log tailing. Alpine gets a supervised OpenRC unit
  (`/etc/init.d/uaeg` via `supervise-daemon`); hosts with neither init get
  the documented no-service behavior.
- **Firewall + certbot** — `--open-firewall` drives the detected firewall
  (ufw or firewalld, permanent + reload); certbot is installed per family,
  with EPEL enabled automatically on the RHEL family when needed.
- **Portable coreutils** — no GNU-only constructs remain (`sort -V` is
  replaced by a prerelease-aware pure-bash comparator in both install.sh and
  updater.sh; `hostname -I` is only a guarded fallback).
- **Windows preparation** — [docs/WINDOWS_SUPPORT.md](../docs/WINDOWS_SUPPORT.md)
  records the full port design (platform layer, ConPTY, Job Objects, SCM
  service, PowerShell installer, path layout, milestones) without shipping
  any of it yet.
- **CI** — new `os-support` job runs the detection/comparator/unit-writer
  suite on the host and inside `alpine:3.20` and `rockylinux:9` containers;
  the unit-test step now globs (fixing the silently-skipped v042 suite).

**Backwards compatibility:** existing Debian 12/13 installations keep the
same paths, the same upgrade contract and the same signed release channel;
the unified installer remains byte-compatible in interface (v1, keyring
unchanged).

---

## 5. Test evidence (this release)

| Suite | Result |
|-------|--------|
| `tests/test_upgrade_contract.sh` (57 contract tests, isolated dirs, real signatures, real PTYs) | **291 PASS / 0 FAIL** (incl. updated T-05/T-31 expectations for the S7 pair-retention contract) |
| Full Python suite (`pytest tests/` minus the network-pinned installer-repair e2e) | pass (incl. 9 new v1.1.0 regression tests: C1 sidecar perms, C2 boot guard, C5 traversal, C8 shell warning, C20 exec_user, E1 legacy-Origin 3x) |
| `tests/test_os_support.sh` (new, 57 checks: detection fixtures for 13 distros, package routing mocks, portable comparator, unit writers, S1 static proofs, busybox-safety) | **ALL PASS** (host) |
| `bash -n` + `shellcheck -S warning` (install.sh, updater.sh, upgrade.sh, uninstall.sh) | clean |

Notable new regression protections: the F4-style harness now also proves the
S1 argv preservation; T-31 proves the matched-pair rollback; the OS suite
proves the comparator is identical in both scripts (drift check).

---

## 6. Recommended follow-ups (priority order)

1. **S3 (supply chain):** record the tag commit SHA + source-tree digest in
   the signed manifest; verify in `verify_release.py`, the updater's
   staging check and the standalone fetch.
2. **Executor hardening sprint (E2–E11):** PTY backlog cap ordering, ring
   buffer locking, session-open failure cleanup, bounded final `waitpid`,
   SIGWINCH to the foreground pgroup, systemd-run probe off the event loop,
   job-artifact retention, reattach PID-identity verification.
3. **Core hardening (C3/C4/C7):** move Store calls off the event loop; fail
   closed on `UAEG_DEV_INSECURE_HTTP` with a public bind; cap tool
   `command`/`env` sizes.
4. **S20 (CI):** shellcheck gate + require green tests before release
   publishing; key 1–5 presence check.
5. **Doctor on non-systemd hosts (C9/C10):** init-aware checks for
   OpenRC, scheme-aware health probes.
6. **T-series:** de-network the installer-repair e2e (local release
   server), replace vacuous mirror-tests, fix the leaky release-server
   trap and count-coupled assertions.
7. **Windows milestones** per [WINDOWS_SUPPORT.md](../docs/WINDOWS_SUPPORT.md).

---

## 7. Language policy check (per the operator's requirement)

All documentation in this repository is English or Bahasa Indonesia
(`docs/UPGRADE_CONTRACT.md` is intentionally Indonesian). A repo-wide CJK
scan finds exactly one text occurrence — `report/UAEG_LIVE_TEST_EVIDENCE.md`
line 37 — which is a **Unicode round-trip test payload inside a code block**
(`printf 'héllo wörld 你好 🚀 ✓'`), i.e. recorded test DATA, not Chinese
prose; altering it would falsify evidence. No Chinese-language documentation
exists. All v1.1.0 documents added by this release are English.
