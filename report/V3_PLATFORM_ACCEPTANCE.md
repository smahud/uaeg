# V3 PLATFORM ACCEPTANCE — UAEG

| Field | Value |
|---|---|
| Date | 2026-12-13 (UTC) |
| Target | v1.1.0 candidate (`c588f3f`/`c57a8eb`/`90d6d73`) |
| Status | **REAL VPS ACCEPTANCE: BLOCKED — NOT STARTED** · container/sandbox-level validation: executed and PASS (see §2) |

## 1. Target matrix and status

First, the officially supported version policy (docs/OS_SUPPORT.md,
re-verified): Debian 12/13, Ubuntu 22.04+ (LTS), RHEL family 8/9/10
(Rocky, Alma, CentOS Stream, Fedora, Amazon Linux), Alpine 3.19+;
Windows = preparation-only. The mandate's five representative targets
map onto that policy as follows.

| Platform | Real-VPS acceptance (20-step procedure) | Evidence class available in this environment |
|---|---|---|
| Debian 12 | **BLOCKED** | Debian 13 sandbox (real userspace) — full install/serve/verify chains only |
| Debian 13 | **BLOCKED** | executed in-sandbox: install (patched, --no-service), serve, MCP over real TLS, key create/revoke, jobs, PTY, backup/restore, upgrade-contract cycles (291 checks) |
| Ubuntu LTS | **BLOCKED** | CI (ubuntu-latest): full 12-job matrix on every push |
| Rocky Linux 9 | **BLOCKED** | CI: digest-pinned rockylinux:9 container runs the os-support suite |
| Alpine 3.20 | **BLOCKED** | CI: digest-pinned alpine:3.20 container + the OpenRC updater suite (13 checks) |

**Container CI and sandbox runs are NOT real VPS acceptance** (no real
systemd/OpenRC supervision, no reboot, no public network, no real
provider). The mandate's rule is applied literally: these legs are
reported as NOT EXECUTED on real hardware.

## 2. What was actually executed (this round, committed tree)

- Fresh install end-to-end (isolated dirs, real TLS, real service
  start) with the real code: PASS (e2e suites; 45 tests).
- MCP protocol over real TLS with a real bearer key: PASS.
- Agent key create → exec → revoke → 401 + containment: PASS.
- Background jobs incl. cap enforcement and restart recovery: PASS.
- PTY open/input/output/resize/close incl. idle sweep: PASS.
- Upgrade v0.3.x→…→v1.1.0 chain, rollback, repair, downgrade refusal,
  key/DB/config preservation: 291/291 contract checks PASS.
- OS detection + package mapping: 56/56; OpenRC upgrade path: 13/13.
- Disaster-recovery cycle (backup → destroy → restore → verify): PASS.

## 3. The 20-step real-VPS procedure (ready for execution)

Per platform, per docs/ACCEPTANCE.md (AT-01…AT-19, 20 steps per the
mandate): fresh install → service registration → startup → TLS
provisioning → health checks → agent key creation → MCP connectivity →
dashboard authentication → command execution → background jobs → PTY
sessions → key revocation → service restart → **OS reboot** → backup →
restore → **upgrade from the latest published v1.0.0 release to the
v1.1.0 candidate** → repair → rollback → uninstall.

## 4. Blocker record

| Field | Value |
|---|---|
| Blocker | no real VPS/VM instances available to this execution environment (containers and loopback-only sandboxes cannot satisfy the mandate: real init supervision, OS reboot, public interfaces) |
| Responsible party | repository owner |
| Required action | provision one disposable VPS per platform in §1 (2 vCPU / 4 GiB recommended); run the 20-step procedure (docs/ACCEPTANCE.md) per host; record raw outputs, environment metadata (OS image, kernel, provider, region) and pass/fail per step |
| Evidence needed to close | timestamped logs per platform incl. the v1.0.0→v1.1.0 upgrade leg and the OS-reboot reconciliation leg |

Until then, Gate G7 (real platform acceptance) is **BLOCKED** and the
production decision in [V3_PRODUCTION_GO_NO_GO.md](V3_PRODUCTION_GO_NO_GO.md)
reflects it.
