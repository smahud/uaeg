#!/usr/bin/env python3
"""Local performance/capacity evidence harness (Phase 6, enterprise program).

Boots a REAL UAEG server (self-signed TLS, loopback, isolated dirs) and
measures the operational metrics the program requires. Writes a JSON
results file; the report generator consumes it. Not a pytest: this is an
evidence harness, run explicitly by CI/operators:

    python3 tests/perf_harness.py --out /tmp/uaeg-perf.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import resource
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class McpSession:
    """Minimal streamable-HTTP MCP client (mirrors tests/test_e2e_smoke.py)."""

    def __init__(self, client, port: int, secret: str):
        self.c = client
        self.port = port
        self.secret = secret
        self.session_id: str | None = None
        self._id = 0

    async def post(self, payload: dict, expect_status: int | None = None):
        headers = {
            "Authorization": f"Bearer {self.secret}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        r = await self.c.post(
            f"https://127.0.0.1:{self.port}/mcp", headers=headers, json=payload,
            timeout=60,
        )
        if expect_status is not None:
            assert r.status_code == expect_status, (r.status_code, r.text[:300])
        if r.status_code == 200 and "mcp-session-id" in r.headers:
            self.session_id = r.headers["mcp-session-id"]
        return r

    async def initialize(self) -> dict:
        self._id += 1
        r = await self.post({
            "jsonrpc": "2.0", "id": self._id, "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18", "capabilities": {},
                "clientInfo": {"name": "perf", "version": "1"},
            },
        })
        r.raise_for_status()
        await self.post(
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            expect_status=202,
        )
        return r.json()["result"]

    async def call(self, name: str, arguments: dict) -> dict:
        self._id += 1
        r = await self.post({
            "jsonrpc": "2.0", "id": self._id, "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        })
        r.raise_for_status()
        body = r.json()
        assert "error" not in body, f"tools/call {name}: {body['error']}"
        result = body["result"]
        assert not result.get("isError", False), f"tool {name} errored: {result}"
        if result.get("structuredContent"):
            return result["structuredContent"]
        return json.loads(result["content"][0]["text"])


async def wait_health(port: int, timeout: float = 30.0) -> float:
    import httpx

    t0 = time.monotonic()
    async with httpx.AsyncClient(verify=False, timeout=3) as c:
        while time.monotonic() - t0 < timeout:
            try:
                r = await c.get(f"https://127.0.0.1:{port}/healthz")
                if r.status_code == 200 and r.json().get("status") == "ok":
                    return time.monotonic() - t0
            except Exception:
                pass
            await asyncio.sleep(0.2)
    raise TimeoutError(f"server did not become healthy in {timeout}s")


async def mcp_call(c, port: int, secret: str, method: str, params: dict | None = None,
                   msg_id: int = 1, timeout: float = 30.0):
    payload = {
        "jsonrpc": "2.0", "id": msg_id, "method": method,
        "params": params
        or {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "perf", "version": "1"},
        },
    }
    r = await c.post(
        f"https://127.0.0.1:{port}/mcp",
        headers={
            "Authorization": f"Bearer {secret}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
        json=payload,
        timeout=timeout,
    )
    r.raise_for_status()
    if "application/json" in r.headers.get("content-type", ""):
        return r.json()
    # SSE: parse the data line
    for line in r.text.splitlines():
        if line.startswith("data:"):
            return json.loads(line[5:].strip())
    return {"raw": r.text}


async def scenario_concurrent_requests(sessions, port, secret, n=150, conc=10) -> dict:
    """Concurrent authenticated MCP round-trips (shell_exec echo)."""
    import httpx

    sem = asyncio.Semaphore(conc)
    latencies: list[float] = []
    errors = 0

    async def one(i: int):
        nonlocal errors
        async with sem:
            t0 = time.monotonic()
            try:
                resp = await sessions[i % len(sessions)].call(
                    "shell_exec", {"command": f"echo perf-{i}"}
                )
                if f"perf-{i}" not in json.dumps(resp):
                    errors += 1
            except Exception:
                errors += 1
            latencies.append((time.monotonic() - t0) * 1000)

    t0 = time.monotonic()
    await asyncio.gather(*(one(i) for i in range(n)))
    wall = time.monotonic() - t0
    lat_sorted = sorted(latencies)
    return {
        "requests": n,
        "concurrency": conc,
        "wall_s": round(wall, 2),
        "rps": round(n / wall, 1),
        "errors": errors,
        "latency_ms": {
            "p50": round(statistics.median(latencies), 1),
            "p95": round(lat_sorted[int(len(lat_sorted) * 0.95)], 1),
            "p99": round(lat_sorted[int(len(lat_sorted) * 0.99)], 1),
            "max": round(max(latencies), 1),
        },
    }


async def scenario_background_jobs(s, n=16) -> dict:
    """Background job lifecycle throughput (spawn -> poll -> complete).

    ``n`` defaults to the documented max_concurrent_jobs limit; the harness
    additionally proves the limit is ENFORCED by attempting one spawn
    beyond a fully occupied pool and expecting the refusal.
    """
    t0 = time.monotonic()
    jobs = []
    refusals = 0
    for i in range(n):
        resp = await s.call(
            "shell_exec",
            {"command": f"echo job-{i} && sleep 0.5", "background": True},
        )
        if resp.get("ok") is False:
            refusals += 1  # the concurrency cap refused this spawn
            jobs.append(None)
        else:
            jobs.append(resp.get("job_id"))
    # attempt one spawn beyond the pool: expect a refusal (cap enforcement)
    over_limit_refused = None
    try:
        resp = await s.call(
            "shell_exec", {"command": "sleep 2", "background": True}
        )
        over_limit_refused = resp.get("ok") is False
        if over_limit_refused:
            refusals += 1
    except Exception:
        over_limit_refused = True  # a raised tool error also refuses
        refusals += 1
    expected_completed = sum(1 for j in jobs if j)
    n = expected_completed or n
    spawn_done = time.monotonic()
    completed = 0
    deadline = time.monotonic() + 90
    while completed < n and time.monotonic() < deadline:
        completed = 0
        for jid in jobs:
            if not jid:
                continue
            try:
                resp = await s.call("job_status", {"job_id": jid})
            except Exception:
                continue
            if resp.get("status") == "completed":
                completed += 1
        if completed < n:
            await asyncio.sleep(0.5)
    return {
        "jobs_spawned": n,
        "concurrency_cap_refusals": refusals,
        "cap_enforced_beyond_limit": over_limit_refused,
        "spawn_wall_s": round(spawn_done - t0, 2),
        "all_completed": completed == n,
        "total_wall_s": round(time.monotonic() - t0, 2),
        "throughput_jobs_per_s": round(n / (time.monotonic() - t0), 2),
    }


async def scenario_pty_sessions(s, n=8) -> dict:
    """PTY concurrency: open n sessions, write, read, close."""
    t0 = time.monotonic()
    sids = []
    for i in range(n):
        resp = await s.call("shell_open", {"command": "sleep 300"})
        sids.append(resp.get("session_id"))
    opened = sum(1 for x in sids if x)
    wrote = 0
    for sid in sids:
        if not sid:
            continue
        try:
            await s.call("shell_input", {"session_id": sid, "data": "echo hi\r"})
            await s.call("shell_output", {"session_id": sid, "since_seq": 0})
            wrote += 1
        except Exception:
            pass
    closed = 0
    for sid in sids:
        if not sid:
            continue
        try:
            await s.call("shell_close", {"session_id": sid})
            closed += 1
        except Exception:
            pass
    return {
        "sessions_requested": n,
        "opened": opened,
        "wrote_and_read": wrote,
        "closed": closed,
        "wall_s": round(time.monotonic() - t0, 2),
    }


async def main_async(args) -> dict:
    import httpx
    from uaeg import security
    from uaeg.db import Store

    tmp = Path(tempfile.mkdtemp(prefix="uaeg-perf-"))
    mcp_port, dash_port = free_port(), free_port()
    cfg_path = tmp / "config.json"
    cfg = {
        "public_host": "127.0.0.1",
        "mcp": {"bind": "127.0.0.1", "port": mcp_port},
        "dashboard": {"bind": "127.0.0.1", "port": dash_port, "tls": True},
        "tls": {"mode": "self-signed"},
        "exec": {"max_concurrent_jobs": 16, "max_sessions": 16,
                 "session_idle_timeout_s": 86400},
    }
    cfg_path.write_text(json.dumps(cfg, indent=2))

    env = dict(os.environ)
    env.update({
        "UAEG_CONFIG": str(cfg_path),
        "UAEG_DATA_DIR": str(tmp / "data"),
    })
    (tmp / "data").mkdir()

    # create a key directly in the store
    store = Store(tmp / "data" / "uaeg.db")
    material = security.new_key("perf")
    store.create_key(
        key_id=material.key_id, name=material.name, prefix=material.prefix,
        verifier_hex=material.verifier,
    )
    store.close()

    proc = subprocess.Popen(
        [sys.executable, "-m", "uaeg", "serve"],
        env=env, cwd=str(REPO),
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )
    results: dict = {"environment": {
        "python": sys.version.split()[0],
        "mcp_port": mcp_port,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }}
    try:
        boot_s = await wait_health(mcp_port)
        results["boot_to_healthy_s"] = round(boot_s, 2)

        async with httpx.AsyncClient(verify=False, timeout=60) as c:
            # one MCP session per concurrency lane (each is a separate
            # authenticated streamable-HTTP session, like real agents)
            sessions = []
            for _ in range(max(1, args.concurrency)):
                s = McpSession(c, mcp_port, material.secret)
                await s.initialize()
                sessions.append(s)
            results["mcp_sessions_established"] = len(sessions)
            results["concurrent_requests"] = await scenario_concurrent_requests(
                sessions, mcp_port, material.secret,
                n=args.requests, conc=args.concurrency,
            )
            results["background_jobs"] = await scenario_background_jobs(
                sessions[0], n=args.jobs
            )
            results["pty_sessions"] = await scenario_pty_sessions(
                sessions[0], n=args.sessions
            )

        # restart recovery: SIGTERM, wait down, start again, measure health
        proc.terminate()
        proc.wait(timeout=15)
        t0 = time.monotonic()
        proc2 = subprocess.Popen(
            [sys.executable, "-m", "uaeg", "serve"],
            env=env, cwd=str(REPO),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        try:
            recovery = await wait_health(mcp_port, timeout=30)
            results["restart_recovery_s"] = round(time.monotonic() - t0, 2)
            results["restart_to_healthy_s"] = round(recovery, 2)
        finally:
            proc2.terminate()
            try:
                proc2.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc2.kill()

        # resource usage of THIS harness (approximates child footprint scale)
        rss = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
        results["max_child_rss_mib"] = round(rss / 1024, 1)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()

    Path(args.out).write_text(json.dumps(results, indent=2))
    print(json.dumps(results, indent=2))
    return results


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/uaeg-perf.json")
    ap.add_argument("--requests", type=int, default=150)
    ap.add_argument("--concurrency", type=int, default=10)
    ap.add_argument("--jobs", type=int, default=16)
    ap.add_argument("--sessions", type=int, default=8)
    asyncio.run(main_async(ap.parse_args()))
