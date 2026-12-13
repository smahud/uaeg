# Capacity Planning

> Scope: the UAEG resource model — a baseline VPS specification, where storage goes over
> time, the built-in concurrency and size limits (with their exact configuration keys
> from `src/uaeg/config.py`), scaling guidance, and the symptoms of a deployment under
> pressure. UAEG is a single-process, single-host gateway: everything here is about one
> VPS, not a cluster.

## Baseline VPS specification (recommendation)

| Component | Recommendation | Rationale |
|-----------|----------------|-----------|
| vCPU | 2 | One asyncio process serving two listeners plus spawned agent commands; agent workloads (builds, compiles) dominate CPU, not the gateway itself |
| RAM | 2 GiB | The gateway's own memory is bounded by design (see below); headroom is for the commands agents run |
| Disk | 20 GiB | OS + `/opt/uaeg` venv + the bounded job-artifact ceiling (4 GiB) + upgrade backups + growth margin |
| Network | public IP, one open TCP port (default 3902) | The MCP endpoint; plus port 80 free during certbot issuance/renewal if you use `--domain` |

> **This is a baseline recommendation, not a measured requirement.** The only measured
> production data point in the repository is the live audit of the MicroTix VPS
> (`report/UAEG_LIVE_BRIDGE_AUDIT.md`, 2026-11-10): a 16 vCPU / 1.9 GiB RAM / 122 GiB
> host running UAEG v0.4.1 used **423 MiB RAM** and **1.4 GiB disk** at audit time.
> That host comfortably exceeds the gateway's needs; size for your *agents' workloads*
> (what they compile, clone, write), not for UAEG itself. Operator-to-validate against
> your actual workload before committing to a plan.

## Storage growth model

All sizes below are bounded by configuration; defaults shown are from
`src/uaeg/config.py`.

### Job artifacts — `/var/lib/uaeg/jobs/<job_id>/`

| Bound | Default | Config key |
|-------|---------|------------|
| Per-stream on-disk cap (stdout, stderr each) | 64 MiB | `exec.max_job_output_bytes` (67108864) |
| Age cutoff for finalized job directories | 14 days | `exec.job_retention_days` |
| Count cap on retained finalized directories | 400 | `exec.job_retention_count` |
| Total ceiling for job artifact storage | 4 GiB | `exec.max_total_job_bytes` (4294967296) |

- When a stream hits the per-stream cap the shim **stops appending**, drains the rest
  (the command never blocks) and writes a `<stream>.truncated` marker; `job_output`
  reports `"truncated_on_disk": true`.
- Retention runs at startup **and hourly** since the 2026-12-13 re-audit
  (`RETENTION_INTERVAL_S = 3600` in `src/uaeg/server.py`), so a long-lived server stays
  bounded without restarts. Running jobs and their output are never touched.
- Worst case for job storage: **4 GiB** (the total ceiling) plus whatever *currently
  running* jobs write — running jobs are never deleted, only warned about.

### Database — `/var/lib/uaeg/uaeg.db` (SQLite, WAL)

| Table / mechanism | Bound |
|-------------------|-------|
| `exec_logs` (audit log) | trimmed to the newest **20,000 rows** by every retention pass (`trim_exec_logs(keep=20_000)`) |
| finalized `jobs` / `sessions` rows | pruned after **90 days** in a final state (`exec.row_retention_days`, default 90, hourly since the 2026-12-13 re-audit; 0 disables) |
| `keys` | unbounded by design (a handful of rows per agent) |
| WAL sidecars (`-wal`/`-shm`) | checkpointed by SQLite; sizes follow write bursts |

Order-of-magnitude estimate: an `exec_logs` row carries timestamp, key identity, tool,
status, exit code, duration, redacted command text, metadata and an output preview —
typically a few hundred bytes to a few KiB. 20k rows is therefore on the order of
**tens of MiB**; with the 90-day row pruning of jobs/sessions, the whole database is
normally well under ~100 MiB. *(Estimate — operator-to-validate on a live deployment;
row width depends heavily on command length.)*

### Other consumers

| Consumer | Size behavior |
|----------|---------------|
| Upgrade backups (`/var/backups/uaeg/upgrade-<ts>/`) | one per upgrade: app copy (newest only) + config + full data snapshot; the **5 newest** are kept by default (`--keep-backups N`) |
| `uaeg db backup` snapshots (`uaeg-backup-<ts>.db`) | one full DB copy per invocation — schedule and prune these yourself if you cron them |
| `/opt/uaeg` application + venv | a few hundred MiB, replaced wholesale on upgrade (stale files pruned since the 2026-12-12 audit, S13) |
| Provider TLS (Let's Encrypt) | negligible |

## Concurrency and size limits

Exact defaults from `src/uaeg/config.py` (all live in the `exec` section unless noted;
all are settable with `uaeg config set <key> <value>` + service restart):

| Limit | Default | Config key | Effect when hit |
|-------|---------|------------|-----------------|
| Concurrent background jobs | 16 | `exec.max_concurrent_jobs` | new `shell_exec(background=true)` requests are rejected with an actionable error until jobs finish or are cancelled |
| Concurrent PTY sessions | 16 | `exec.max_sessions` | `shell_open` fails with `session limit reached (N); close unused sessions with shell_close first` |
| PTY idle timeout | 86,400 s (24 h) | `exec.session_idle_timeout_s` | the hourly sweep closes sessions idle beyond this (0 disables); abandoned shells no longer hold a slot forever (2026-12-13 fix) |
| Per-stream sync `shell_exec` capture | 1 MiB | `exec.max_output_bytes` (1048576) | bytes beyond the cap are counted but discarded; `stdout_truncated`/`stderr_truncated` report the loss |
| Per-stream background job file cap | 64 MiB | `exec.max_job_output_bytes` (67108864) | on-disk truncation marker (above) |
| Total job artifact storage | 4 GiB | `exec.max_total_job_bytes` (4294967296) | oldest finalized directories removed; running jobs only warned, never deleted |
| Job directory retention | 14 d / 400 dirs | `exec.job_retention_days` / `exec.job_retention_count` | pruned by the hourly pass |
| Finalized DB row retention | 90 days | `exec.row_retention_days` | rows pruned by the hourly pass |
| PTY ring buffer per session | 256 KiB | `exec.pty_buffer_bytes` (262144) | slow readers lose the oldest bytes (`truncated: true`) |
| MCP request body | **8 MiB — hard cap** | *(not configurable; `MCP_MAX_BODY_BYTES` in `src/uaeg/app.py`)* | oversized requests are refused before authentication |
| Dashboard request body | **1 MiB — hard cap** | *(not configurable; shared body reader)* | oversized requests refused |

### Memory model

The gateway's own memory is deliberately bounded: synchronous output capture is capped
per stream (1 MiB), PTY output lives in fixed ring buffers (256 KiB × sessions), job
output goes to disk (never memory), and the audit log holds only previews. What is
*not* bounded is whatever the agents themselves run — 16 concurrent jobs each allowed
to be a compiler will use what compilers use. Plan RAM for the workload, not the
gateway.

## Scaling guidance

- **Vertical only.** UAEG is a single-process, single-host design (one SQLite database,
  two listeners, no message broker, no external control plane — see
  [ARCHITECTURE.md](./ARCHITECTURE.md)). To handle more load, resize the VPS.
- **Horizontal would need external coordination** and is out of scope: multiple UAEG
  hosts do not share keys, jobs, sessions or the audit log. Running several independent
  gateways (one VPS + one key set each) is fine and is the only supported "scale-out"
  shape — coordination across them is the operator's problem.
- **Tuning direction:** raise `exec.max_concurrent_jobs` / `exec.max_sessions` only if
  the RAM/CPU headroom is really there; lower `exec.max_total_job_bytes` and
  `exec.max_job_output_bytes` when disk is tight (see remedies below).

## Signs of pressure and remedies

| Symptom | Where you see it | Remedy |
|---------|------------------|--------|
| `session limit reached (16); close unused sessions with shell_close first` | agent-facing error from `shell_open` | close abandoned sessions (`uaeg sessions list`, `sudo uaeg sessions kill <ID>`); the 24 h idle sweep also clears them; raise `exec.max_sessions` if genuinely needed |
| `concurrent background job limit reached (16); wait for running jobs to finish (job_list), cancel them (job_cancel), or raise exec.max_concurrent_jobs in the configuration` | agent-facing error from background `shell_exec` | `uaeg jobs list`, `sudo uaeg jobs cancel <JOB_ID>` for runaway jobs; raise `exec.max_concurrent_jobs` with headroom |
| `LOW DISK: only N MiB free under /var/lib/uaeg` | service log (hourly pass, < 256 MiB free) | free space — see below; doctor FAILs below 200 MiB |
| `<stream>.truncated` markers / `"truncated_on_disk": true` | job directories, `job_output` | expected for verbose jobs; redirect chatty output to files inside the command, or raise `exec.max_job_output_bytes` |
| `job artifact retention: ... running jobs alone hold N bytes (cap M) - the cap cannot be met while they run` | service log | running jobs alone exceed `exec.max_total_job_bytes` — cancel or wait; they are never auto-deleted |
| Sync `shell_exec` responses truncated (`stdout_truncated`) | tool result | move the work to a background job (64 MiB/stream on disk) or read the output in slices |

### Disk-pressure playbook (quick)

```bash
du -sh /var/lib/uaeg/jobs/* | sort -h | tail    # biggest job directories
uaeg jobs list --limit 20                        # what is still running
sudo uaeg jobs cancel <JOB_ID>                   # stop a runaway job (SIGTERM/SIGKILL)
uaeg config set exec.max_job_output_bytes 8388608   # 8 MiB/stream, then restart:
sudo uaeg service restart
```

Retention also runs hourly on its own (`exec.job_retention_*`,
`exec.max_total_job_bytes`), so a healthy deployment self-cleans; manual cleanup of
*completed* job directories is safe (job metadata stays in the DB; `job_output` stops
serving the removed files). Full procedure: [TROUBLESHOOTING.md](./TROUBLESHOOTING.md)
section 10.

## Sizing worksheet

1. **Base:** OS (~2-4 GiB) + `/opt/uaeg` + venv (~0.5 GiB) + DB (< 0.1 GiB typically).
2. **Job ceiling:** `exec.max_total_job_bytes` (default 4 GiB) — reserve at least this
   under `/var/lib`.
3. **Upgrade headroom:** one backup ≈ data dir + app; the disk-space guard refuses an
   upgrade without enough free space per filesystem (backup root, install dir, `/tmp`).
   Reserve roughly 1.2 × (app + data) + 50 MiB (the historically documented planning
   figure; the guard itself is per-filesystem since the 2026-12-12 audit).
4. **Agent workload:** what your agents build/clone/write — usually the dominant term.
5. **Alert margin:** keep ≥ 1 GiB free at all times (see
   [MONITORING_AND_ALERTING.md](./MONITORING_AND_ALERTING.md)); a full disk is the
   precondition for database corruption.

## See also

- [CONFIGURATION.md](./CONFIGURATION.md) — the full config schema and validation rules
- [MONITORING_AND_ALERTING.md](./MONITORING_AND_ALERTING.md) — disk and restart alerts
- [ARCHITECTURE.md](./ARCHITECTURE.md) — execution subsystems and bounded-memory design
- [TROUBLESHOOTING.md](./TROUBLESHOOTING.md) — disk-space and limit-error walkthroughs
- [UPGRADE_AND_ROLLBACK.md](./UPGRADE_AND_ROLLBACK.md) — upgrade disk-space preconditions
