# CROSS-PLATFORM ACCEPTANCE — UAEG

| Field | Value |
|---|---|
| Date | 2026-12-13 (UTC) |
| Repository / commit | https://github.com/smahud/uaeg — v1.1.0 remediation state (`32a33fd` + reports commit) |
| Status | **PROCEDURES PREPARED — REAL-VPS EXECUTION BLOCKED** (no VPS/VM access from the engineering sandbox) |

## 1. Support matrix under test (per docs/OS_SUPPORT.md)

| Platform | Init system | Matrix status |
|---|---|---|
| Debian 12 | systemd | Full |
| Debian 13 | systemd | Full |
| Ubuntu LTS (supported) | systemd | Full |
| Rocky Linux 9 | systemd | Full |
| Alpine 3.19+ | OpenRC | Full |

## 2. What WAS validated without a real VPS (this session)

| Validation | Environment | Result |
|---|---|---|
| OS detection + package mapping + portable comparators | host + Alpine 3.20 container + Rocky 9 container (digest-pinned, CI os-support job) | 56/56 PASS |
| **OpenRC upgrade-path behavior** (init detection, rc-service dispatch, init-script coordinate parsing, /healthz VERSION verification) | functional harness with fake rc-service + init scripts (`tests/test_updater_openrc.sh`, CI os-support job) | 13/13 PASS |
| Upgrade contract (fresh install → verified upgrade → rollback → repair, incl. signature failures, downgrade refusal, interrupted states) | isolated dirs + local git remotes (`tests/test_upgrade_contract.sh`) | 292/292 PASS |
| Installer smoke (no-service mode) + serve-from-installed-location MCP round-trip | CI installer job | PASS (required check) |
| Unit/e2e suites incl. real TLS + MCP protocol + dashboard auth | CI test job, Python 3.11/3.12/3.13 | PASS (required check) |

**These are container/isolated-environment results. Per the program rules they do NOT substitute for real-VM acceptance.**

## 3. The 19-step acceptance procedure (executable per platform)

For EACH representative real VPS (Debian 12, Debian 13, Ubuntu LTS, Rocky 9, Alpine 3.20), run and record:

| # | Step | Command (representative) | Expected |
|---|---|---|---|
| 1 | Fresh installation | `curl -fsSLO …/install.sh && curl -fsSLO …/install.sh.sha256 && sha256sum -c install.sh.sha256 && sudo bash install.sh --public-ip <ip> --self-signed --yes` | exit 0; signature-verified source fetch message |
| 2 | Service registration | `systemctl is-enabled uaeg` / `rc-update show default` | enabled |
| 3 | Service startup | `sudo uaeg service start` | exit 0 |
| 4 | TLS provisioning | `sudo uaeg doctor` | certificate check PASS, SAN covers host |
| 5 | Health verification | `curl -sk https://127.0.0.1:3902/healthz` | `{"status":"ok","version":"1.1.0",…}` |
| 6 | Agent-key creation | `sudo uaeg generate --name pt` | key shown once; verifier-only storage |
| 7 | MCP connection | initialize over streamable HTTP with Bearer | 200 + serverInfo |
| 8 | Authenticated execution | `shell_exec` echo | output matches |
| 9 | Background job | background `sleep 1` → poll status | running → completed, exit 0 |
| 10 | PTY operation | `shell_open` → `shell_input` → `shell_output` → `shell_close` | full lifecycle |
| 11 | Dashboard authentication | login with password; wrong password ×5 | session issued; lockout + Retry-After |
| 12 | Key revocation | `sudo uaeg keys revoke <ID>` | running jobs/PTYs of the key terminated; key 401 |
| 13 | Service restart | `sudo uaeg service restart` | data preserved (keys/jobs intact) |
| 14 | OS reboot | `sudo reboot` → re-login | service auto-started; interrupted sessions reconciled |
| 15 | Safe upgrade | `sudo uaeg update` | verified chain; /healthz reports the NEW version; keys/DB/config preserved |
| 16 | Repair | `sudo uaeg repair` | re-install of the installed version; nothing reset |
| 17 | Rollback | `sudo uaeg rollback` (list) → `sudo uaeg rollback --backup <ID>` | explicit-id restore; pre-upgrade state back |
| 18 | Backup restoration | `uaeg db backup --out /tmp/b.db` → destroy → restore → `uaeg db check` | keys identical; quick_check ok |
| 19 | Uninstall | `sudo bash uninstall.sh` then `--purge --yes` on a clone | confirmation enforced; kept-then-purged paths match output |

Record per step: OS version, kernel (`uname -r`), Python version, UAEG SHA, commands, output, expected vs actual, evidence link (terminal capture), PASS/FAIL.

## 4. Blocker and closure path

**Blocker**: the engineering sandbox cannot provision real VPS/VM instances (no cloud credentials). Per the program's no-false-evidence rules, no PASS is claimed.

**To close**: the operator runs the §3 procedure on disposable staging VPS instances per platform (estimated 0.5 day/platform); results are appended to this file with evidence links, and `PRODUCTION_READINESS_DECISION.md` is updated.
