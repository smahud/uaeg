# Temporary-Key Access Test Evidence - 2026-12-15

## Context

The owner reported that their usual agent was having connection problems
reaching this VPS and issued a temporary agent key to test the gateway from
an external hosted agent. This file records what was tested and observed so
the run leaves an audit-trail entry, consistent with how this repository
records operational evidence.

Key under test (secret withheld; the owner revokes it after the test):

- name: `speedtest`
- key id: `k-4369e70e5509`
- permission mode: `all`

## What was tested

1. MCP `initialize` handshake over HTTPS from an external network against
   `https://speedtest.yapsidarussalam.or.id:3902/mcp` (standard
   `Authorization: Bearer` presentation).
2. `server_info` tool call to confirm the execution context.
3. Repository state inspection on the VPS (`git status`, branch list, log).
4. The git write path end to end: commit on a temporary branch, merge into
   `main`, push to GitHub with a disposable owner-issued PAT (revoked after
   the test). No other branch remains on the remote.

## Results

| Check | Result |
| --- | --- |
| MCP `initialize` (HTTP) | 200 OK, protocol version 2025-03-26 |
| Server identity | UAEG 1.1.3, host `speedtest`, exec user root |
| Key acceptance | accepted (name `speedtest`, id `k-4369e70e5509`, mode `all`) |
| Round-trip latency (3 samples) | TCP connect ~64 ms; full initialize 195-203 ms |
| Repo state before the test | clean working tree on `main` at `f033aab`, in sync with origin |
| Open PRs / issues at test time | none / none |

## Interpretation

The gateway itself is healthy: the TLS listener answers quickly, a freshly
generated key is accepted from an external network in the standard Bearer
presentation, and command execution works end to end. The connection problems
the owner saw with their other agent therefore do not originate from the UAEG
service on this VPS; they are more likely on the agent side or an intermittent
network path.

## Follow-ups

- The owner revokes the temporary agent key and the disposable GitHub PAT.
- No code changes were required; this report file is the only artifact.
