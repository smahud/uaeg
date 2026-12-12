# Long-Term Reliability Report — 2026-12-13

How the 2026-12-13 hardening program changed UAEG's behavior under failure,
over months and years of operation. Baseline: HEAD `d9eeb22`.

## 1. Resource lifecycle — every resource now bounded

| Resource | Owner | Bound (after program) | Cleanup path |
|---|---|---|---|
| PTY sessions | SessionManager | `exec.max_sessions` live + 60 s exit grace, then evicted | reaper → `_mark_exited` (fd swap under close-lock) → registry pop |
| PTY output | per session | `exec.pty_buffer_bytes` ring (256 KiB default) | overwritten in-place (ring) |
| PTY input backlog | per session | 1 MiB pending-input cap (rejected beyond) | drain on tty-writable |
| Job processes | shim | lifetime of the command | exit file + reap; cancel escalates TERM→KILL on group liveness |
| Job output files | shim | **`exec.max_job_output_bytes` per stream (64 MiB default)** — NEW | `.truncated` marker; job-dir retention at startup |
| Job directories | JobManager | **14 days / newest 400 finished dirs** — NEW; running jobs never pruned | `cleanup_job_artifacts` at server start |
| Audit log rows | Store | 20,000 rows (existing B-11) | startup trim |
| MCP request bodies | listener | **8 MiB, pre-auth** — NEW | 413 reject |
| Dashboard bodies | per endpoint | 1 MiB shared capped reader (now universal) | 413 reject |
| Dashboard sessions | SessionStore | idle + absolute timeouts, pruned on create | expiry + revoke-on-rotation |
| Login throttle state | LoginThrottle | 4,096 tracked IPs, pruned | sliding window |
| Upgrade backups | updater | `--keep-backups` (≥1 kept, matched app+data+config pair) | prune_backups |
| Install backups | installer | **`.upgrade-bak-*` older than 1 day cleaned at upgrade start** — NEW | startup sweep |
| TLS material | tlsutil | 397-day validity, 30-day rotation window | atomic replace |

## 2. Graceful shutdown (unchanged contract, verified)

SIGTERM/SIGINT stop both listeners together; supervision aborts the whole
service if EITHER listener dies (no half-alive state). Detached background
jobs deliberately survive (FR-009) — that is their contract. PTYs are
terminated, watchers cancelled, store closed. New in this program: nothing —
verified via the existing suite (`test_amain_returns_nonzero_when_listener_crashes`
et al.).

## 3. Crash recovery — what a restart now guarantees

| Crash point | Before | After |
|---|---|---|
| Between PTY fork and DB insert | orphan shell, registered ghost session | **full unwind**; no orphan (H-13) |
| Job shim dies without exit file (reboot/SIGKILL) | `interrupted` (honest) — unchanged | unchanged + regression suite |
| Same-boot PID recycling between service restarts | recycled pid reattached/signalled — could kill an unrelated root process group | **start-time identity check**: `interrupted`/`cancelled` recorded, nothing signalled (H-11) |
| Installer killed mid-`cp -a` (upgrade backup) | partial backup trusted by rollback → live tree destroyed | **completeness marker + rename-aside restore**; live tree never destroyed by a partial backup (H-08) |
| `install.sh --repair` on nested data/config layouts | **data dir pruned — keys/DB deleted** | prune excludes operator dirs (H-05) |
| Updater rollback with failed data restore | service restarted against missing/partial data → fresh empty DB overwrote evidence | **service left STOPPED** with recovery pointer (H-10) |
| Cert corrupt/expired at startup | fail-closed load probe (manual/certbot), silent staleness (self-signed) | + loud self-signed rotation with fingerprint, expiry warnings for all modes (H-02) |

## 4. Storage resilience

- Startup `LOW DISK` warning below 256 MiB free under the data dir; `uaeg doctor`
  fails its disk check below 200 MiB (new, H-26).
- Job output can no longer grow without bound (cap + retention, H-12): the
  classic `yes`-as-a-job disk filler is contained while keeping the command
  running to completion with an honest `truncated_on_disk: true` report.
- `uaeg db backup` provides verified, online, consistent snapshots for
  pre-change insurance (H-27); restore procedure documented.
- The updater's per-filesystem disk preflight (S10) is unchanged and remains
  the guard against ENOSPC during upgrades; the installer now preflights its
  own application backup too (H-08).

## 5. Long-running stability

- Every fixed defect carries a regression test; 284 pytest functions plus
  the two shell suites run green (see [TEST_RESULTS_HARDENING_2026-12-13.md](./TEST_RESULTS_HARDENING_2026-12-13.md)).
- Concurrency-sensitive paths re-verified: PTY feed now lock-protected
  against loop-reader × termination-worker interleaving (H-28); the final
  blocking `waitpid(0)` in PTY termination is bounded (D-state child can no
  longer pin a worker thread forever).
- The full DB layer remains synchronous-on-loop by documented trade-off
  (accepted risk: sub-ms WAL ops under one RLock; no external long write
  transactions exist in the product; see BUG_FIX_REGISTER.md for the revisit
  trigger).
- **Not executed in this environment:** a true 24-hour soak with RSS/fd/task
  monitoring on a systemd host. The container-based OS suites and CI jobs
  cover the functional matrix; the soak remains an explicit gap, tracked as
  NOT EXECUTED (no claims made).

## 6. Configuration durability

- Configuration remains strictly validated, atomic (tmp+rename), and
  version-tolerant: the one new field (`exec.max_job_output_bytes`) is
  optional with a default — pre-hardening config files load unchanged
  (regression-tested).
- Broken configs still fail closed; unknown fields are still rejected by the
  installer's pre-deploy schema probe (the 2026-11-08 incident class), which
  is exactly why the new field shipped as optional-with-default rather than
  required.

## 7. Operational resilience checklist (operator-facing)

| Capability | Command / behavior |
|---|---|
| Verified DB snapshot while running | `sudo uaeg db backup` |
| DB integrity check | `sudo uaeg db check` (and in `uaeg doctor`) |
| Cert identity/expiry | printed at startup; `uaeg doctor` |
| Disk headroom | `uaeg doctor` (disk space check) + startup LOW DISK warning |
| Bounded job output | default 64 MiB/stream; tune `exec.max_job_output_bytes` |
| Job history retention | auto (14 d / newest 400, finished only) |
| Init-system-agnostic status | `uaeg status`, `uaeg doctor` (systemd + OpenRC) |
| Safe upgrade with rollback | `sudo bash install.sh` / `sudo bash upgrade.sh` (unchanged contract v3) |
