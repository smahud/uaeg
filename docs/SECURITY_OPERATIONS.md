# Security Operations

> Scope: the operator's ongoing **security regime** for a production UAEG
> instance — the threat summary, key lifecycle procedures, dashboard password
> management, anomaly monitoring, the honest limits of the local audit trail,
> and an incident quick-reference. Deployment hardening is
> [PRODUCTION_DEPLOYMENT.md](./PRODUCTION_DEPLOYMENT.md); the underlying model
> is [SECURITY.md](./SECURITY.md); the honest limits are
> [LIMITATIONS.md](./LIMITATIONS.md).

UAEG authenticates the agent, protects the transport, and restricts the
dashboard. It does **not** constrain what an authenticated agent can do. All
security work downstream of that fact is about protecting the *key* and the
*network path* — never about containing the agent.

## Threat summary

**One compromised agent key = full root on the host, BY DESIGN.**

| Concern | Status |
|---------|--------|
| Transport confidentiality/integrity | Protected — TLS mandatory on the public MCP listener; never a silent plain-HTTP fallback |
| Key material at rest | Protected — only SHA-256 verifiers stored; config mode 0600; secrets never persisted or logged |
| Unauthorized API use | Protected while the key stays secret — 256-bit CSPRNG keys, bearer auth per request, immediate revocation |
| Dashboard exposure | Mitigated by password login (scrypt, server-side sessions, CSRF + Origin checks, per-IP lockout) + network placement |
| Host OS integrity | **Not protected** — an authenticated agent has full root: it can read/modify/delete anything, stop UAEG, rewrite firewall rules, destroy the OS (FR-020) |
| `restricted_paths` | **Advisory only** — usage rules told to the agent; a root shell bypasses them trivially (FR-014) |

## The supported deployment profile — ONLY

- A **dedicated VPS** with **no sensitive business data** on the execution
  host. There is no supported "shared" or "hardened multi-tenant" profile:
  every key is root-equivalent, so the host must be disposable
  ([PRODUCTION_DEPLOYMENT.md](./PRODUCTION_DEPLOYMENT.md)).
- If any "not protected" row above is unacceptable for your use case, do not
  deploy UAEG on that machine. This is a deliberate trade-off, not an
  oversight.

## Key lifecycle procedures

One key per agent, named after the agent. Key IDs are `k-` + 12 hex
characters; listings show only a short prefix (`uaeg_9mKQ…`), so the audit
log can identify keys without ever holding the secret.

| Stage | Command | Behavior |
|-------|---------|----------|
| Generate | `sudo uaeg generate --name "my-agent"` | Secret (48-char `uaeg_...`) printed **once**; only a SHA-256 verifier is stored |
| Review | `uaeg keys list` | ID, name, prefix, status, mode, created, last used |
| **Revoke (suspected compromise)** | `sudo uaeg keys revoke <KEY_ID>` | Immediate `401` for new requests **and containment**: the key's live PTY sessions are terminated (SIGHUP then SIGKILL) and its running background jobs cancelled (SIGTERM then SIGKILL, status `cancelled`); the command prints the containment result |
| Rotate (routine hygiene) | `sudo uaeg keys rotate <KEY_ID>` | Replacement issued **before** the old key is revoked (never leaves you keyless); old row kept for audit; terminates nothing; agent must be reconfigured with the new secret |

Rules of thumb:

- **On any suspicion of compromise: revoke first, then investigate.**
  Containment is automatic and scoped — revoking one key never touches
  another key's sessions or jobs.
- Rotation is continuity, not containment. Never "rotate" a key you believe
  is compromised — revoke it.
- Revoke anything unused or suspicious; keep the active set minimal.
- Opt out of containment per revocation with `--keep-processes` only when
  you deliberately want the processes to survive (e.g. forensics) — the
  default is the safe direction.

## Dashboard password management

```bash
sudo uaeg pass
```

- Stored as a salted **scrypt** hash in `/var/lib/uaeg/dashboard-pass.json`
  (mode 0600, atomic writes); minimum 12 characters, unique; interactive and
  hidden-input only — never scripted or auto-generated.
- Takes effect immediately (no restart) and **invalidates every existing
  dashboard session** — anyone logged in is logged out on change.
- It is a separate credential from the MCP agent keys: rotating it never
  touches them.
- Until a password exists, the dashboard runs in legacy unauthenticated mode
  and MUST stay on a private bind; a public (`0.0.0.0`) bind requires a
  password AND `dashboard.tls: true`, or the service refuses to start
  (fail-closed).
- Deleting the password file while the service runs does not silently
  disable login — authentication stays enforced and logins fail until the
  file is restored or `uaeg pass` is re-run (v0.3.4 hardening).
- Sessions: server-side and revocable; idle timeout 30 min, absolute cap 12 h
  (`dashboard.session_idle_timeout_s` / `dashboard.session_absolute_timeout_s`);
  per-IP lockout after 5 failed logins within 15 minutes.

## Monitoring for anomalies

The execution audit trail (`exec_logs`, dashboard **Logs** tab) records:
timestamp, key identity (key ID and name), tool, status, exit code, duration,
the **command text** (secret-redacted), plus metadata and an output preview.

What to watch for:

| Signal | Where | Possible meaning |
|--------|-------|-------------------|
| Commands you did not expect | Logs tab / `exec_logs` | Misuse of a key, or a compromised agent |
| `uaeg keys list` `LAST USED` advancing for a key whose agent should be idle | `uaeg keys list` | Key in use by someone else |
| Repeated dashboard `login failed` from one source | service log | Brute-force attempt (lockout is built in; review anyway) |
| `self-signed certificate ROTATED ... fingerprint ...` you did not cause | service log | `public_host` changed — someone reconfigured the host |
| Jobs/sessions counts growing without agent activity | `uaeg status` | Runaway or abandoned work |

Redaction boundaries to understand when reviewing:

- Environment variable values are **not logged** — pass secrets via `env`.
- Command text is redacted best-effort (high-confidence secret shapes →
  `***REDACTED***`) before storage in `exec_logs`, job/session metadata,
  dashboard previews, and journal lines.
- **Raw job output files are never altered**: a secret printed to a
  background job's stdout/stderr is on disk verbatim under
  `/var/lib/uaeg/jobs/<job_id>/` — readable only by the root operator.

## Audit-trail integrity — an honest limitation

The audit trail lives in the local SQLite database and the local service log.
**A root agent — which is every authenticated agent — can modify or delete
both.** `exec_logs` is an accountability tool for honest agents and an
investigation aid; it is **not** tamper-proof against the very principal it
monitors.

UAEG ships no log-forwarding feature. If you need stronger assurance than
"best-effort local records", forward logs **off-box** as they are produced —
e.g. journald remote logging or a syslog shipper to a host the agents cannot
reach — and treat the forwarded copy as the authoritative record. The
specific forwarding setup is outside UAEG and **to be validated by the
operator**: no forwarding mechanism exists in the product today, and nothing
in the local trail can prove one was configured.

## Incident quick-reference

| Situation | Immediate action | Detail |
|-----------|------------------|--------|
| Suspected key compromise | `sudo uaeg keys revoke <KEY_ID>` (containment included), then investigate the Logs tab | this page — Key lifecycle procedures |
| Suspected dashboard password compromise | `sudo uaeg pass` (invalidates all sessions), check the log for `login succeeded from` | this page |
| Service will not start / half-down | `uaeg doctor`; `sudo journalctl -u uaeg -n 50 --no-pager` | [TROUBLESHOOTING.md](./TROUBLESHOOTING.md) |
| Database corrupt (`quick_check` fails, startup exit 2) | Restore from backup or reinitialize + reissue keys | [DISASTER_RECOVERY.md](./DISASTER_RECOVERY.md) |
| Failed upgrade | Auto-rollback already ran (exit 2); verify, then `sudo uaeg rollback --backup <ID>` if needed | [DISASTER_RECOVERY.md](./DISASTER_RECOVERY.md) |
| Agent stopped or damaged UAEG itself | Provider console → assess → restore snapshot | [TROUBLESHOOTING.md](./TROUBLESHOOTING.md#recovery-procedure-fr-020) |

A dedicated `docs/INCIDENT_RESPONSE.md` is referenced by this documentation
set but **does not exist in the repository at the time of writing — to be
validated by the operator**. Until it exists, the authoritative procedures
are [TROUBLESHOOTING.md](./TROUBLESHOOTING.md#recovery-procedure-fr-020)
(recovery procedure FR-020) and
[DISASTER_RECOVERY.md](./DISASTER_RECOVERY.md) (scenario playbook). Suspect a
security-relevant bug? Open an issue at
https://github.com/smahud/uaeg/issues — never post secrets or verifier
material publicly.

## See also

- [SECURITY.md](./SECURITY.md) — the full threat model, redaction rules, supply-chain controls
- [OPERATIONS_RUNBOOK.md](./OPERATIONS_RUNBOOK.md) — routine monitoring tasks
- [PRODUCTION_DEPLOYMENT.md](./PRODUCTION_DEPLOYMENT.md) — deployment hardening checklist
- [BACKUP_AND_RESTORE.md](./BACKUP_AND_RESTORE.md) — what to back up, RPO/RTO
- [DISASTER_RECOVERY.md](./DISASTER_RECOVERY.md) — recovery scenarios with exact commands
- [TROUBLESHOOTING.md](./TROUBLESHOOTING.md) — symptom-driven diagnosis and the FR-020 recovery procedure
- [LIMITATIONS.md](./LIMITATIONS.md) — known limitations, honestly stated
