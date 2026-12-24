# Security

UAEG's security model: what is protected, what is not, how keys and TLS work, how to harden
a deployment, and the recovery prerequisites you must have in place **before** an agent does
something destructive.

## The model in one paragraph

UAEG authenticates the agent, protects the transport, and restricts the dashboard by network
placement. It does **not** constrain what an authenticated agent can do: by design, an
authenticated key is equivalent to a root shell on the VPS (FR-005, FR-010, FR-013). Every
security decision downstream of that fact is about protecting the *key* and the *network
path*, never about containing the *agent*.

## Threat model

| Concern | Status | Notes |
|---------|--------|-------|
| Transport confidentiality/integrity | Protected | TLS is mandatory on the public MCP listener; UAEG never silently falls back to plain HTTP (FR-017). The only bypass is the explicit `UAEG_DEV_INSECURE_HTTP=1` development escape hatch, which serves plain HTTP on the MCP listener with a loud warning — never for production |
| Key material at rest | Protected | Only SHA-256 verifiers are stored; the config file is mode 0600; plaintext secrets are never persisted or logged |
| Unauthorized API use | Protected while the key stays secret | 256-bit CSPRNG keys, bearer auth checked on every request, immediate revocation (FR-005, FR-012) |
| Anonymous public execution | Blocked | No valid bearer token, no MCP protocol handling — `401` before anything else |
| Dashboard exposure | Mitigated by password login + network placement | Loopback bind by default; since v0.3.0 `sudo uaeg pass` enables a native password login (scrypt hash, server-side sessions, CSRF + Origin checks, per-IP lockout — IPv6 sources are throttled per /64). A wildcard bind requires `allow_public` + `dashboard.tls` + a password; since the 2026-12-13 final audit ANY non-loopback bind requires a password (or the explicit, discouraged `dashboard.allow_lan_no_password` opt-out) or the service refuses to start; optional CIDR allowlist (FR-015, FR-018) |
| Host OS integrity | **Not protected** | An authenticated agent has full root: it can read/modify/delete anything, stop UAEG, rewrite firewall rules, or destroy the OS (FR-020) |
| "Restricted" paths | **Not protected** | `restricted_paths` are advisory rules told to the agent; a root shell bypasses them trivially (FR-014) |
| Secrets inside commands | Redacted in logs (best effort) | Command text persisted in the audit log, job/session metadata, dashboard previews, and journal lines has high-confidence secret shapes masked with `***REDACTED***` (see [below](#secret-redaction-in-logs)); raw job output files are not altered |
| Processes started by a revoked key | Contained on revocation | Revoking terminates the key's live PTY sessions (SIGHUP then SIGKILL) and cancels its running background jobs (SIGTERM then SIGKILL, status `cancelled`); opt out with `--keep-processes` / `{"keep_processes": true}`. Rotation terminates nothing |

If any row in the "not protected" block is unacceptable for your use case, do not deploy
UAEG on that machine. This is a deliberate MVP trade-off, not an oversight
([PRD](./PRD.md) section 13; [LIMITATIONS.md](./LIMITATIONS.md)).

## Key handling

- **Generation:** secrets are 48-character `uaeg_...` strings carrying 256 bits of entropy
  from the operating system CSPRNG (FR-005).
- **Display:** the full secret is printed exactly once, at `generate`/`rotate` time. Store
  it immediately; it cannot be recovered.
- **Storage:** only a SHA-256 verifier is stored in the database. Listings show a short
  prefix (`uaeg_9mKQ…`) and the audit log identifies keys by key ID and name, so you can
  identify keys without ever having the secret.
- **Revocation:** immediate for new requests — the next call with a revoked key gets
  `401` — and it contains the key's running work: live PTY sessions are terminated (SIGHUP
  then SIGKILL) and running background jobs are cancelled (SIGTERM then SIGKILL, status
  `cancelled`). Opt out per revocation with the CLI `--keep-processes` flag or the
  dashboard JSON body `{"keep_processes": true}`; the dashboard revoke response reports
  the result (`containment`: `terminated_sessions`, `terminated_jobs`). Revoking one key
  never touches another key's sessions or jobs.
- **Hygiene:** one key per agent, named after the agent. Per-agent keys give per-agent audit
  trails and surgical revocation. On any suspicion of compromise: revoke first — since 0.2.0
  that also terminates the key's live sessions and jobs — then investigate.
- **Rotation is continuity, not containment:** `uaeg keys rotate` revokes the old key ID and
  creates a NEW key ID entry (the old row is kept for audit); the agent must be reconfigured
  with the new secret. Rotation deliberately terminates nothing — it is routine credential
  hygiene for a key that is still trusted, not the response to a compromise.
- **Accepted presentations (K-1, fixed 2026-12-16):** a valid key is accepted as the literal
  `Authorization: Bearer <key>` header (recommended), a doubled `Bearer Bearer <key>`, the
  raw token in `Authorization`, an `X-API-Key`/`API-Key` header, HTTP Basic with the key as
  username (also the wire form of `https://<key>@host/mcp` userinfo), or a
  `?key=`/`?api_key=`/`?apikey=`/`?token=` query parameter. Every presentation feeds the
  SAME single SHA-256 verifier lookup — presentation never weakens the credential: a wrong
  or foreign value in any slot simply fails the lookup (401). Duplicate `Authorization`
  headers are still rejected outright (anti-smuggling, audit B), and a database failure
  during resolution still fails closed. Query parameters are accepted for client
  compatibility only; URLs can be logged by intermediate proxies, so prefer a header form
  wherever the platform allows one ([USAGE.md](./USAGE.md)).

## TLS guidance

- Prefer a real domain plus certbot (Let's Encrypt) — hosted clients trust it with zero
  configuration ([INSTALL.md](./INSTALL.md)).
- Public IP only: use `manual` mode with a trusted certificate that covers the IP address.
- Self-signed mode is for local testing with `curl -k`; most hosted agents will refuse it
  ([LIMITATIONS.md](./LIMITATIONS.md)).
- Watch certificate expiry — `uaeg doctor` reports subject, SAN, and expiry. Certbot
  standalone renewals need port 80 free, like issuance.

### Self-signed certificate lifecycle (2026-12-13 hardening)

Since the 2026-12-13 audit, BOTH the installer and the runtime provision self-signed
certificates through one shared module (`uaeg.tlsutil`) — previously two diverging
openssl invocations could produce a certificate with an invalid SAN (or, worse, no SAN
at all). The lifecycle contract is:

- **One correctly typed SAN per host**: hostnames get `DNS:`, IPv4/IPv6 literals get
  `IP:`. A certificate without a SAN is never generated — generation failure is an
  error, not a degraded fallback.
- **Reuse only when provably valid**: an existing pair is reused only when it parses,
  the key matches the certificate, a SAN still covers the configured `public_host`, and
  it does not expire within 30 days. The startup log then prints
  `self-signed certificate reused ... (fingerprint sha256:...)`.
- **Loud rotation**: if the host changed or the certificate is near expiry, the pair is
  regenerated at the next start and the log warns that the fingerprint changed — clients
  that pinned the old fingerprint must re-import the new one. UAEG never silently
  replaces a certificate.
- **Atomicity**: generation writes to temporary files and renames into place, so a
  crash cannot leave a certificate without its key.

## Request-level hardening (2026-12-13)

- **Duplicate `Authorization` headers are rejected** with `400` on `/mcp`. Different
  HTTP stacks disagree about which of two headers wins — UAEG refuses the ambiguity
  (request-smuggling hardening) instead of silently picking one.
- **Authentication fails closed on database errors**: if the key store cannot be read
  during authentication the request is denied (`401`) — never a crash, never a bypass.
- **MCP request bodies are capped** (8 MiB) centrally on the MCP listener — declared
  `Content-Length` and streamed/chunked bodies alike — BEFORE authentication, and every
  dashboard endpoint (including `POST /api/keys/{id}/permissions`, which previously
  bypassed the cap) enforces the shared 1 MiB body reader.
- **`UAEG_DEV_INSECURE_HTTP=1` is loopback-only**: the service refuses to start when the
  escape hatch is set and either listener is bound to a non-loopback address — plain
  HTTP must never carry bearer tokens or dashboard cookies off the machine.

## Operational hardening

- **Dedicated VPS.** Never install UAEG on a machine with data or access you cannot afford
  to lose. Assume the agent will eventually run `rm -rf` or equivalent.
- **Snapshots before destructive experiments.** A provider snapshot/restore you have
  actually tested is an operational prerequisite (FR-020).
- **Firewall.** Only the MCP port (default 3902/tcp) is public by default. Open 3903 only
  when the dashboard is deliberately public (`--dashboard-bind public`: password + HTTPS).
- **Set a dashboard password.** Run `sudo uaeg pass` so the login is enforced even on a
  LAN bind; a 12+ character unique password is required.
- **CIDR allowlist.** If the dashboard is LAN-bound, also set
  `network.allowed_dashboard_cidrs` so a misconfigured bind cannot silently expose it.
  Since 0.2.0 an invalid CIDR entry is a clear startup error (fail closed) — it can no
  longer be silently ignored or silently disable the allowlist.
- **Separate keys per agent** and revoke anything unused or suspicious.
- **Keep TLS valid** and renewal working.
- **Back up the database**: `sudo uaeg db backup` writes a verified, transactionally
  consistent snapshot (safe while the service runs) under `/var/lib/uaeg/`.
- **Watch disk space**: `uaeg doctor` checks free space under the data directory and the
  service logs a `LOW DISK` warning below 256 MiB free — a full disk is the precondition
  for database corruption.
- **Review the audit log** (dashboard Logs tab) for commands you did not expect.

## The documented limitation (FR-020)

Full root execution means an agent can, intentionally or not:

- stop, mask, or uninstall UAEG itself (`systemctl stop uaeg`, `rm -rf /opt/uaeg`);
- change firewall rules and lock you out of the network path;
- damage or destroy the operating system.

**Recovery prerequisites** — have these working *before* you need them:

1. Out-of-band access to the provider console (VNC/serial shell) that does not depend on
   SSH, UAEG, or the VPS firewall.
2. A recent snapshot, plus a restore procedure you have rehearsed at least once.

The recovery procedure itself is documented step by step in
[TROUBLESHOOTING.md](./TROUBLESHOOTING.md#recovery-procedure-fr-020).

## Audit log guarantees

What the execution log (`exec_logs`, dashboard Logs tab) records: timestamp, key identity
(key ID and name), tool, status, exit code, duration, and the **command text**, plus
metadata and an output preview. Boundaries to understand:

- **Environment variable values are not logged.** Passing a secret via `env` keeps it out
  of the audit log.
- **Command text is redacted before storage** (see below): high-confidence secret shapes
  are masked, so `export API_KEY=sk-live-...` is stored as `export
  API_KEY=***REDACTED***`. Redaction is best-effort, not a guarantee — prefer `env` for
  secrets when the workflow allows it.

### Secret redaction in logs

Command text stored in the audit log (`exec_logs`), job metadata (jobs table), session
metadata (sessions table), session previews on the dashboard, and journal log lines is
passed through `security.redact_secrets()` before it is persisted or emitted. Only
high-confidence secret shapes are masked, so ordinary shell commands are not mangled:

- `Authorization: Bearer/Basic/Token` header and assignment values →
  `Authorization: Bearer ***REDACTED***`
- URLs with embedded credentials → `https://user:***REDACTED***@host`
- well-known token shapes → `***REDACTED***`: `uaeg_`, `ghp_`-style GitHub tokens, `sk-`
  keys, `AKIA` AWS access key IDs, `xox[baprs]-` Slack tokens, `AIza` Google API keys,
  JWTs
- PEM private key blocks → `<redacted private key>`
- `password=` / `passwd=` / `secret=` / `token=` / `api_key=` / `access_key=` /
  `client_secret=` / `aws_secret_access_key=` assignments → the name is kept, the value is
  masked with `***REDACTED***`

What is **not** redacted:

- **Raw job output files.** `/var/lib/uaeg/jobs/<job_id>/` files are never altered; a
  secret an agent prints to a background job's stdout/stderr is on disk verbatim.
- **The agent's own output.** The authenticated agent still receives its own full
  stdout/stderr via `job_output`/`shell_output`; only what UAEG writes into its own logs
  and metadata is masked.
- The root operator can inspect the raw files under `/var/lib/uaeg/jobs/<job_id>/`
  directly.
- Environment variable values passed to `shell_exec` were never logged (unchanged).

## Release authenticity (v0.3.3; key rotated at v0.3.4)

Every release ships `uaeg-manifest.json` + `uaeg-manifest.json.sig` — an
Ed25519 signature over the manifest that lists each asset's SHA-256. The
upgrade bootstrap embeds the trusted public keys and refuses to execute any
updater whose manifest is not signed by one of them or whose bytes do not
match the signed manifest (a checksum fetched next to a script is never
treated as publisher identity). CI re-verifies the signature and every asset
hash before a release is published; anyone can audit a checkout with
`python3 release/verify_release.py`. Key rotation is exceptional and
operator-visible — policy in [BOOTSTRAP.md](./BOOTSTRAP.md).

**Key rotation at v0.3.4:** releases up to and including v0.3.3 were signed
with `uaeg-release-1`; from v0.3.4 on, manifests are signed with
`uaeg-release-2`. The v0.3.4 bootstrap's keyring trusts BOTH keys, so
historical releases still verify for version pins; holders of a v0.3.3-era
bootstrap must re-download `upgrade.sh` ONCE (the documented exceptional
recovery in [BOOTSTRAP.md](./BOOTSTRAP.md)) before they can upgrade to
v0.3.4+. Fail-closed either way: an unverifiable manifest is never executed.

## Supply-chain controls (enterprise program 2026-12-13)

The CI pipeline that gates every release enforces:

- **Immutable pinning** — every third-party GitHub Action is pinned to a full
  commit SHA (tags and branches are mutable); the Alpine/Rocky test containers
  are pinned by registry digest.
- **Dependency audit from the source of truth** — pip-audit audits the pinned
  runtime dependencies derived from `pyproject.toml` itself (not a duplicated
  list).
- **Secret scanning** — gitleaks scans the full reachable git history on every
  push (a leaked agent key or release signing key is directly exploitable).
- **SBOM** — every release ships a CycloneDX 1.5 software bill of materials
  (`uaeg-sbom.cdx.json` + `.sha256`) generated from the tagged tree's
  `pyproject.toml`.
- **Strict release gate** — a release is only published from a commit whose
  AUTHORITATIVE latest `CI` run on that exact SHA completed successfully with
  every required job present and green (older failed runs superseded by a
  newer successful re-run do not block; an older successful run never
  authorizes over a newer failed one).

## v0.3.4 hardening notes

- **Dashboard authentication fails closed on runtime deletion.** Deleting
  `/var/lib/uaeg/dashboard-pass.json` while the service runs no longer
  silently disables login (including on public binds); authentication stays
  enforced and logins fail until the file is restored or `sudo uaeg pass` is
  run. Previously the dashboard reverted to the legacy unauthenticated mode
  mid-run — reachable by any agent, since agents run as root by design.
- **Non-loopback dashboard binds require a password (2026-12-13 final
  audit, F1).** A passwordless dashboard bound to a specific LAN address
  (e.g. `192.168.1.10`) used to hand every network-adjacent host the full
  operator API (agent-key creation = root execution) with no login. The
  service now refuses to start for any non-loopback bind without a
  password; the legacy behavior survives only behind the explicit
  `dashboard.allow_lan_no_password=true` opt-in.
- **In-flight synchronous commands are contained on revocation (2026-12-13
  final audit, N4).** Revoking a key now also terminates its in-flight
  synchronous `shell_exec` processes (previously only PTY sessions and
  background jobs), with the same (boot_id, pid_start) identity proof
  before any signal. Since 2026-12-25 this also holds for the CLI path
  (`uaeg keys revoke`), which previously left such a command running for up
  to an hour.
- **A passwordless dashboard only answers to its own names (2026-12-25).**
  Requests must address it by IP literal, `localhost`, `public_host`, the
  machine's hostname or the configured bind; any other `Host` gets `403`.
  This closes DNS rebinding, where a hostile web page opened by the operator
  could create agent keys. With a password set nothing changes.
- **Login throttling aggregates IPv6 sources per /64 (2026-12-13 final
  audit, F2).** A public IPv6 bind previously gave an address-rotating
  attacker a fresh failure budget per attempt; the lockout now engages
  across the whole /64.
- **Agent-side key scoping.** Sessions and background jobs are owned by the
  key that created them: cross-key read/input/close/cancel attempts are
  rejected, and `shell_sessions`/`job_list` return only the caller's entries.
  This bounds blast radius between agent keys; it is not a sandbox (every key
  is still root-equivalent). The dashboard and CLI remain operator-level.
- **Request-body caps apply to chunked bodies too.** The 1 MiB JSON body cap
  is enforced by a streaming reader, not only via the `Content-Length` header.
- **PTY lifecycle.** A session's final output chunk and exit code are
  preserved for ~60 s after the process exits; shim processes of finished
  background jobs are reaped deterministically (no zombie accumulation); a
  failed DB insert during job spawn kills the just-spawned process instead of
  orphaning it.
- **Parameter clamps.** `shell_exec` timeouts are clamped server-side
  (1..3600 s), `job_list` limits (0..500), `shell_resize` geometry (2..1000).
- **Config fails closed.** A scalar value where a config section object
  belongs (e.g. `"tls": "certbot"`) is now a load error instead of silently
  reverting that whole section to defaults.

## Reporting

Suspect a security-relevant bug (e.g. auth bypass, key disclosure)? Open an issue at
https://github.com/smahud/uaeg/issues. Do not post secrets or verifier material in
public issues.
