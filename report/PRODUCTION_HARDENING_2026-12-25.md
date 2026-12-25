# Production hardening audit — 2026-12-25

Base: `main` @ `5a556e0` (v1.1.6). No features added. Released as v1.1.7. Regression tests: `tests/test_unit_regression_hardening_20261225.py`,
`tests/test_unit_regression_shell_20261225.py`.

## Fixed — runtime

| # | Severity | Defect in v1.1.6 | Fix |
|---|---|---|---|
| 1 | Critical | Redaction regex was quadratic: 80 KB of hyphenated text blocked the event loop (all clients) for ~27 s | Bounded URL-scheme length |
| 2 | Critical | `shell_exec` of `server &` blocked until the timeout, then killed the daemon (CPython 3.11 `proc.wait()` also waits for the pipes) | Watch the process exit itself; keep draining inherited pipes |
| 3 | High | Private keys were stored in the audit log: previews are cut to 2 KiB before redaction, so the END line was missing | Mask unterminated PEM blocks to the end |
| 4 | High | `uaeg keys revoke` left in-flight synchronous commands running (up to 3600 s) although SECURITY.md promised containment | On-disk identity markers read by the CLI |
| 5 | High | DNS rebinding against the passwordless dashboard (Origin equals Host for the attacker's domain) | Host validation in passwordless mode |
| 6 | High | Dashboard binds `""`, `null`, `::0`, `0` bypassed the public-bind opt-in and TLS requirement; `"allow_public": "false"` enabled it | Semantic wildcard check, strict config types |
| 7 | High | Saving Permissions in the dashboard reverted every `uaeg config set` made since startup | Update only that field of the file on disk |
| 8 | Medium | A failed DB commit left the transaction open; the next commit persisted it (ghost "running" jobs) | Roll back on every failure |
| 9 | Medium | Multi-byte characters split across output pages became U+FFFD in both pages | Character-safe paging |
| 10 | Medium | SIGPIPE ignored inside jobs and PTY sessions (`yes \| head` misbehaved) | Restore default dispositions |
| 11 | Medium | `job_list` applied the limit before the owner filter; other keys could hide a key's jobs | Filter in SQL |
| 12 | Medium | Wildcard certificates (`*.example.com`) refused by installer/doctor | RFC 6125 matching |
| 13 | Medium | Thousands of pre-auth DB lookups per request through `?key=…&key=…` | At most 8 candidates |
| 14 | Medium | PTY: `call_later` used from worker threads; unbounded final drain on the event loop; serial shutdown could exceed `TimeoutStopSec` | Loop-thread timer, 1 MiB bound, parallel shutdown |
| 15 | Low | Active dashboard users logged out after 30 min; unbounded stored commands; retention could delete a just-started job; no expiry warning for self-signed certificates; per-minute netinfo journal lines; raw tracebacks for DB/permission/NUL-byte errors; config written without fsync; missed revocation re-check for PTY sessions | Individually fixed |

## Fixed — installer and updater

| # | Severity | Defect in v1.1.6 | Fix |
|---|---|---|---|
| 16 | High | Healthy upgrades rolled back on busy hosts: startup retention reduces row counts, verification called it data loss | Retention is a note; lost keys/unreadable tables still fail |
| 17 | High | SSH disconnect mid-upgrade left a half-installed app without rollback | HUP/PIPE handled; rollback continues into a log file |
| 18 | High | `--repair`/`--port` on a custom data dir re-pointed the service to an empty database | Unnamed directories come from the service unit |
| 19 | High | `--version v1.1.6` (leading `v`) skipped signature-backed source verification | Normalize; refuse a manifest of another release |
| 20 | High | Data dir nested in the install dir deleted on Alpine (`--repair`) and by `uninstall.sh` without `--purge` | BusyBox-safe path check; refuse |
| 21 | Medium | Disk check ignored that all copies share one filesystem | Sum per mount point, including the rollback copy |
| 22 | Medium | Symlinked `/opt/uaeg`: the backup was only the link | Resolve symlinks |
| 23 | Medium | Failed fresh install could not be retried; `--main` refused as tampering; interrupted-restore detection never matched; silent exit on BusyBox `hostname -I`; SIGPIPE race in systemd detection | Individually fixed |

## Behaviour changes to know before releasing

- Mistyped config values (e.g. `"16"` for a number) now stop startup with a clear message.
- A passwordless dashboard opened through an unrelated DNS name now answers `403`.
- Upgrades need more free space up front (they refuse instead of failing half-way).
- `docs/OS_SUPPORT.md`: Ubuntu 22.04 and RHEL 8 are no longer listed as fully supported.
  They could not install/verify releases; based on upstream versions, not tested here.

- Release key rotated to `uaeg-release-8`: every existing host must download `upgrade.sh`
  once more before it can upgrade (`docs/BOOTSTRAP.md`).

## Open — owner decision

- Key policy: `BOOTSTRAP.md` retires old release keys, but keys 1–3 are still trusted and
  `release.yml` requires all eight public keys, so a compromised key cannot be removed.
- Not verified on real systemd, OpenRC, Alpine or RHEL hosts.
