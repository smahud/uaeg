#!/usr/bin/env python3
"""fleet_simulation.py — N virtual environments of "server × client via uaeg".

Simulates, inside one machine (an internal network), the exact production
condition the gateway ships for: an operator VPS running UAEG and a hosted
AI agent (an MCP client) connecting to it over HTTPS + TLS + bearer key,
issuing real commands. The simulation runs at fleet scale:

  - ``--envs N``       N fully isolated environments (default 100). Every
                       environment has its own config dir, data dir, SQLite
                       store, self-signed TLS certificate, generated agent
                       key, and a REAL ``uaeg serve`` subprocess bound to
                       its own loopback TCP ports (an internal network of
                       server×client pairs).
  - ``--concurrency C`` how many environments are live simultaneously
                       (default 10 — the fleet executes in waves).
  - client side       the OFFICIAL MCP Python SDK client (``ClientSession``
                       over Streamable HTTP), exactly like a hosted agent
                       platform — plus raw-HTTP auth-isolation controls.

Every environment executes the full command battery through uaeg:

  initialize → tools/list (13 tools) → server_info → shell_exec (sync,
  env injection, cwd, stderr + nonzero exit, timeout kill) → background
  job lifecycle (exec/status/wait/output/list/cancel) → PTY lifecycle
  (open/input/output/resize/sessions/close) → client reconnect → two
  CONCURRENT clients on the same server → auth-isolation controls
  (no-credential 401, foreign-key 401, garbage-key 401).

Exit code 0 means: every environment completed, EVERY command was executed
successfully by uaeg (commands_ok == commands_total) and every negative
control behaved fail-closed. Any single failure -> exit 1, with the full
per-environment evidence written to the JSON results file.

Usage:
    python3 scripts/fleet_simulation.py --envs 100 --concurrency 10 \\
        --json /tmp/fleet-results.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import httpx

REPO = Path(__file__).resolve().parents[1]

#: The complete UAEG tool surface, for the tools/list comparison.
UAEG_TOOLS = {
    "server_info", "shell_exec", "shell_open", "shell_input", "shell_output",
    "shell_resize", "shell_close", "shell_sessions", "job_status",
    "job_output", "job_wait", "job_cancel", "job_list",
}

MCP_HEADERS_BASE = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
}


# ----------------------------------------------------------------------
# Counters
# ----------------------------------------------------------------------
class Counters:
    """Global command/control accounting (single-threaded event loop)."""

    def __init__(self) -> None:
        self.commands_total = 0
        self.commands_ok = 0
        self.controls_total = 0
        self.controls_ok = 0

    def command(self, ok: bool) -> None:
        self.commands_total += 1
        if ok:
            self.commands_ok += 1

    def control(self, ok: bool) -> None:
        self.controls_total += 1
        if ok:
            self.controls_ok += 1


# ----------------------------------------------------------------------
# Environment (one "virtual environment": one server + client wiring)
# ----------------------------------------------------------------------
class FleetEnv:
    """One isolated environment: own dirs, ports, key, server process."""

    def __init__(self, idx: int, base: Path, mcp_port: int, dash_port: int):
        self.idx = idx  # 1-based environment id
        self.root = base / f"env-{idx:03d}"
        self.cfg_dir = self.root / "etc" / "uaeg"
        self.data_dir = self.root / "var" / "lib" / "uaeg"
        self.mcp_port = mcp_port
        self.dash_port = dash_port
        self.key_id = ""
        self.key_prefix = ""
        self.secret = ""
        self.proc: subprocess.Popen | None = None
        self.log_path = self.root / "server.log"
        self._log_fh = None
        self.boot_s = 0.0

    def setup(self) -> None:
        """Create dirs + config, and generate the environment's agent key."""
        from uaeg import security
        from uaeg.db import Store

        self.cfg_dir.mkdir(parents=True)
        self.data_dir.mkdir(parents=True)
        cfg = {
            "public_host": "127.0.0.1",
            "mcp": {"bind": "127.0.0.1", "port": self.mcp_port},
            "dashboard": {"bind": "127.0.0.1", "port": self.dash_port},
            "tls": {"mode": "self-signed"},
            "exec": {"max_concurrent_jobs": 16, "max_sessions": 16,
                     "session_idle_timeout_s": 3600},
        }
        (self.cfg_dir / "config.json").write_text(json.dumps(cfg, indent=2))
        store = Store(self.data_dir / "uaeg.db")
        material = security.new_key(f"fleet-{self.idx:03d}")
        store.create_key(
            key_id=material.key_id, name=material.name,
            prefix=material.prefix, verifier_hex=material.verifier,
        )
        store.close()
        self.key_id = material.key_id
        self.key_prefix = material.prefix
        self.secret = material.secret

    # -- server lifecycle ------------------------------------------------
    def start_server(self) -> None:
        env = dict(os.environ)
        env.update({
            "UAEG_CONFIG": str(self.cfg_dir / "config.json"),
            "UAEG_DATA_DIR": str(self.data_dir),
        })
        self._log_fh = open(self.log_path, "wb")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "uaeg", "serve"],
            cwd=str(REPO), env=env,
            stdout=self._log_fh, stderr=subprocess.STDOUT,
        )

    def stop_server(self) -> None:
        if self.proc is not None:
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=5)
            self.proc = None
        if self._log_fh is not None:
            self._log_fh.close()
            self._log_fh = None

    def server_log_tail(self, limit: int = 1500) -> str:
        try:
            return self.log_path.read_text(errors="replace")[-limit:]
        except OSError:
            return ""


async def wait_health(port: int, timeout: float = 30.0) -> float:
    t0 = time.monotonic()
    async with httpx.AsyncClient(verify=False, timeout=3) as c:
        while time.monotonic() - t0 < timeout:
            try:
                r = await c.get(f"https://127.0.0.1:{port}/healthz")
                if r.status_code == 200 and r.json().get("status") == "ok":
                    return time.monotonic() - t0
            except Exception:  # noqa: BLE001 - poll loop
                pass
            await asyncio.sleep(0.2)
    raise TimeoutError(f"server did not become healthy in {timeout}s")


# ----------------------------------------------------------------------
# The official-SDK client battery (the "hosted agent" side)
# ----------------------------------------------------------------------
def _sdk_http(secret: str) -> httpx.AsyncClient:
    ctx = ssl._create_unverified_context()  # noqa: SLF001 - self-signed certs
    return httpx.AsyncClient(
        verify=ctx,
        headers={"Authorization": f"Bearer {secret}"},
        timeout=httpx.Timeout(30.0, read=300.0),
        follow_redirects=True,
    )


@asynccontextmanager
async def sdk_session(env: FleetEnv):
    """An official MCP SDK ClientSession against this environment's server,
    over real TLS, authenticated with the environment's own bearer key —
    the exact stack a hosted agent platform runs."""
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    url = f"https://127.0.0.1:{env.mcp_port}/mcp"
    http = _sdk_http(env.secret)
    try:
        async with streamable_http_client(url, http_client=http) as (
            read, write, _sid
        ):
            async with ClientSession(read, write) as session:
                yield session
    finally:
        await http.aclose()


async def _call(rec: list, counters: Counters, session, name: str,
                args: dict) -> dict | None:
    """One tools/call command: counted, recorded, JSON-parsed.

    Returns the parsed result dict (``{"isError": True}`` on a tool-level
    error) or None when the call itself could not complete.
    """
    try:
        res = await session.call_tool(name, args)
    except Exception as exc:  # noqa: BLE001 - the battery captures all
        counters.command(ok=False)
        rec.append((f"tools/call {name}", False, repr(exc)[:200]))
        return None
    ok = not res.isError
    counters.command(ok=ok)
    text = res.content[0].text if res.content else ""
    if not ok:
        rec.append((f"tools/call {name}", False, text[:160]))
        return {"isError": True}
    try:
        return json.loads(text) if text else {}
    except json.JSONDecodeError:
        return {"_raw": text}


async def run_battery(env: FleetEnv, foreign_secret: str,
                      counters: Counters) -> tuple[list, bool, str]:
    """Execute the full command battery against this environment's server."""
    from uaeg import __version__ as uaeg_version

    rec: list[tuple[str, bool, str]] = []
    marker = f"fleet-{uuid.uuid4().hex[:10]}"
    ok_all = True

    def check(name: str, ok: bool, detail: str = "") -> None:
        nonlocal ok_all
        if not ok:
            ok_all = False
        rec.append((name, ok, detail[:200]))

    def tool_ok(r: dict | None) -> bool:
        return r is not None and "isError" not in r

    try:
        async with sdk_session(env) as session:
            # -- the canonical hosted-agent flow -------------------------
            init = await session.initialize()
            counters.command(ok=init.serverInfo.name == "UAEG")
            check("initialize handshake (UAEG server)",
                  init.serverInfo.name == "UAEG",
                  f"server={init.serverInfo.name}")

            tools = await session.list_tools()
            names = {t.name for t in tools.tools}
            counters.command(ok=names == UAEG_TOOLS)
            check("tools/list (13 UAEG tools)", names == UAEG_TOOLS,
                  "" if names == UAEG_TOOLS else f"got {sorted(names)}")

            si = await _call(rec, counters, session, "server_info", {})
            check("server_info identity + version",
                  tool_ok(si) and si.get("service") == "UAEG"
                  and si.get("version") == uaeg_version,
                  str(si)[:160])

            # -- shell_exec semantics --------------------------------------
            r = await _call(rec, counters, session, "shell_exec",
                            {"command": f"echo {marker} && id -u"})
            check("shell_exec: stdout + exit 0",
                  tool_ok(r) and r.get("exit_code") == 0
                  and marker in r.get("stdout", ""),
                  str(r)[:160])

            injected = f"injected-{marker}"
            r = await _call(rec, counters, session, "shell_exec",
                            {"command": 'printf %s "$FLEET_TEST_VAR"',
                             "env": {"FLEET_TEST_VAR": injected}})
            check("shell_exec: environment injection",
                  tool_ok(r) and injected in r.get("stdout", ""),
                  str(r)[:160])

            r = await _call(rec, counters, session, "shell_exec",
                            {"command": "pwd", "cwd": "/tmp"})
            check("shell_exec: working directory honored",
                  tool_ok(r) and "/tmp" in r.get("stdout", ""),
                  str(r)[:160])

            r = await _call(rec, counters, session, "shell_exec",
                            {"command": f"echo err-{marker} >&2; exit 7"})
            check("shell_exec: stderr captured + exit code propagated",
                  tool_ok(r) and r.get("exit_code") == 7
                  and f"err-{marker}" in r.get("stderr", ""),
                  str(r)[:160])

            r = await _call(rec, counters, session, "shell_exec",
                            {"command": "sleep 5", "timeout_seconds": 1})
            check("shell_exec: timeout kill enforced",
                  tool_ok(r) and r.get("timed_out") is True,
                  str(r)[:160])

            # -- background job lifecycle ----------------------------------
            r = await _call(rec, counters, session, "shell_exec",
                            {"command": f"echo bg1-{marker}; sleep 1; "
                                        f"echo bg2-{marker}",
                             "background": True})
            job_id = (r or {}).get("job_id", "")
            check("background job spawn", bool(job_id), str(r)[:160])

            st = await _call(rec, counters, session, "job_status",
                             {"job_id": job_id})
            check("job_status reports the job",
                  tool_ok(st) and st.get("job_id") == job_id,
                  str(st)[:160])

            jw = await _call(rec, counters, session, "job_wait",
                             {"job_id": job_id, "timeout_seconds": 30})
            check("job_wait returns exit 0",
                  tool_ok(jw) and jw.get("exit_code") == 0,
                  str(jw)[:160])

            jo = await _call(rec, counters, session, "job_output",
                            {"job_id": job_id})
            jo_text = json.dumps(jo or {})
            check("job_output captures both markers",
                  f"bg1-{marker}" in jo_text and f"bg2-{marker}" in jo_text,
                  jo_text[:160])

            jl = await _call(rec, counters, session, "job_list", {})
            check("job_list includes the job",
                  job_id in json.dumps(jl or {}))

            r = await _call(rec, counters, session, "shell_exec",
                            {"command": "sleep 30", "background": True})
            job2 = (r or {}).get("job_id", "")
            jc = await _call(rec, counters, session, "job_cancel",
                            {"job_id": job2})
            check("job_cancel executes", tool_ok(jc) and bool(job2),
                  str(jc)[:160])
            st2 = await _call(rec, counters, session, "job_status",
                             {"job_id": job2})
            check("cancelled job reports 'cancelled'",
                  tool_ok(st2) and st2.get("status") == "cancelled",
                  str(st2)[:160])

            # -- PTY lifecycle ---------------------------------------------
            so = await _call(rec, counters, session, "shell_open",
                             {"command": "bash"})
            pty_id = (so or {}).get("session_id", "")
            check("PTY open (interactive bash)", bool(pty_id), str(so)[:160])

            pty_marker = f"pty-{marker}"
            await _call(rec, counters, session, "shell_input",
                        {"session_id": pty_id, "data": f"echo {pty_marker}",
                         "add_newline": True})

            pty_seen = False
            for _ in range(6):  # bounded poll for the bash echo round-trip
                await asyncio.sleep(0.4)
                out = await _call(rec, counters, session, "shell_output",
                                  {"session_id": pty_id})
                if pty_marker in json.dumps(out or {}):
                    pty_seen = True
                    break
            check("PTY input -> output round-trip", pty_seen)

            rr = await _call(rec, counters, session, "shell_resize",
                             {"session_id": pty_id, "cols": 120, "rows": 40})
            check("PTY resize", tool_ok(rr), str(rr)[:160])

            ss = await _call(rec, counters, session, "shell_sessions", {})
            check("shell_sessions lists the PTY",
                  pty_id in json.dumps(ss or {}))

            sc = await _call(rec, counters, session, "shell_close",
                             {"session_id": pty_id})
            check("PTY close", tool_ok(sc), str(sc)[:160])

        # -- reconnect: a brand-new client after the session ended ------
        marker2 = f"reconnect-{uuid.uuid4().hex[:8]}"
        async with sdk_session(env) as session2:
            init2 = await session2.initialize()
            counters.command(ok=init2.serverInfo.name == "UAEG")
            check("client reconnect handshake", init2.serverInfo.name == "UAEG")
            r = await _call(rec, counters, session2, "shell_exec",
                            {"command": f"echo {marker2}"})
            check("reconnected client executes commands",
                  tool_ok(r) and marker2 in r.get("stdout", ""),
                  str(r)[:160])

        # -- two CONCURRENT clients on the same server -------------------
        ma = f"conc-a-{uuid.uuid4().hex[:8]}"
        mb = f"conc-b-{uuid.uuid4().hex[:8]}"
        outcomes: list[bool] = []

        async def one_client(tag: str) -> None:
            async with sdk_session(env) as s:
                ini = await s.initialize()
                counters.command(ok=ini.serverInfo.name == "UAEG")
                rr2 = await _call(rec, counters, s, "shell_exec",
                                  {"command": f"echo {tag}"})
                outcomes.append(
                    tool_ok(rr2) and tag in rr2.get("stdout", "")
                )

        await asyncio.gather(one_client(ma), one_client(mb))
        check("two concurrent clients execute in parallel",
              len(outcomes) == 2 and all(outcomes))

        # -- auth-isolation controls (fail-closed, raw HTTP) --------------
        url = f"https://127.0.0.1:{env.mcp_port}/mcp"
        payload = {
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                       "clientInfo": {"name": f"fleet-{env.idx}", "version": "1"}},
        }
        ctx = ssl._create_unverified_context()  # noqa: SLF001
        async with httpx.AsyncClient(verify=ctx, timeout=20.0) as c:
            cases = [
                ("auth isolation: no credential -> 401", {}),
                ("auth isolation: foreign key (another environment's) -> 401",
                 {"Authorization": f"Bearer {foreign_secret}"}),
                ("auth isolation: garbage key -> 401",
                 {"Authorization": "Bearer uaeg_not_a_valid_key_000000"}),
            ]
            for label, headers in cases:
                status = None
                try:
                    resp = await c.post(url, json=payload,
                                       headers={**MCP_HEADERS_BASE, **headers})
                    status = resp.status_code
                    ok = status == 401
                except Exception as exc:  # noqa: BLE001
                    ok = False
                    label = f"{label} ({exc!r:.80})"
                counters.control(ok=ok)
                check(label, ok,
                      f"HTTP {status}" if status is not None else "transport error")
        return rec, ok_all, ""
    except Exception as exc:  # noqa: BLE001 - battery captures everything
        check("battery completed without transport crash", False, repr(exc)[:300])
        return rec, False, repr(exc)[:300]


# ----------------------------------------------------------------------
# Fleet driver
# ----------------------------------------------------------------------
async def run_env(env: FleetEnv, foreign_secret: str, counters: Counters,
                  env_timeout: float) -> dict:
    """Boot one environment, run the battery, stop the server, report."""
    t0 = time.monotonic()
    rec: list = []
    completed = False
    crash = ""
    try:
        env.start_server()
        async with asyncio.timeout(env_timeout):
            env.boot_s = await wait_health(env.mcp_port)
            rec, ok_all, crash = await run_battery(env, foreign_secret,
                                                   counters)
            completed = ok_all
    except Exception as exc:  # noqa: BLE001 - evidence, never a crash
        crash = repr(exc)[:300]
        rec.append(("environment completed", False, crash))
        counters.command(ok=False)
    finally:
        env.stop_server()
    failed_checks = [{"check": n, "detail": d} for n, ok, d in rec if not ok]
    if failed_checks and crash:
        log_tail = env.server_log_tail()
        if log_tail:
            failed_checks.append({"check": "server.log (tail)", "detail": log_tail})
    return {
        "id": env.idx,
        "mcp_port": env.mcp_port,
        "key_id": env.key_id,
        "key_prefix": env.key_prefix,
        "boot_s": round(env.boot_s, 2),
        "wall_s": round(time.monotonic() - t0, 2),
        "completed": completed,
        "checks_total": len(rec),
        "checks_ok": sum(1 for _, ok, _ in rec if ok),
        "failed_checks": failed_checks,
    }


async def run_fleet(args) -> dict:
    from uaeg import __version__ as uaeg_version
    import mcp as mcp_pkg

    base = Path(args.base_dir).resolve()
    base.mkdir(parents=True, exist_ok=True)

    def port_for(idx: int) -> int:
        return 20000 + 2 * (idx - 1)  # below the ephemeral range

    envs: list[FleetEnv] = []
    for i in range(1, args.envs + 1):
        mcp_port, dash_port = port_for(i), port_for(i) + 1
        for p in (mcp_port, dash_port):
            with socket.socket() as s:
                try:
                    s.bind(("127.0.0.1", p))
                except OSError:
                    sys.exit(
                        f"fleet port {p} already in use - another fleet run "
                        "may be active"
                    )
        envs.append(FleetEnv(i, base, mcp_port, dash_port))

    t_start = time.monotonic()
    print(f"uaeg fleet simulation: {args.envs} virtual environments, "
          f"concurrency {args.concurrency}")
    for e in envs:
        e.setup()
    print(f"prepared {len(envs)} isolated environments "
          f"(own config/data/TLS/key per environment) in "
          f"{time.monotonic() - t_start:.1f}s")

    counters = Counters()
    results: list[dict] = []
    sem = asyncio.Semaphore(args.concurrency)

    async def guarded(e: FleetEnv, foreign: str) -> None:
        async with sem:
            r = await run_env(e, foreign, counters, args.env_timeout)
            results.append(r)
            state = "OK  " if r["completed"] else "FAIL"
            print(f"[env {r['id']:3d}/{args.envs}] {state} "
                  f"boot={r['boot_s']:5.1f}s wall={r['wall_s']:6.1f}s "
                  f"checks {r['checks_ok']}/{r['checks_total']}",
                  flush=True)

    # environment i is probed with environment (i mod N)+1's key:
    # cross-environment key isolation (one environment must never accept
    # another environment's credential).
    tasks = [
        asyncio.create_task(guarded(e, envs[(i + 1) % len(envs)].secret))
        for i, e in enumerate(envs)
    ]
    await asyncio.gather(*tasks)

    wall = time.monotonic() - t_start
    failures = [f for f in results if not f["completed"]]
    passed = (
        not failures
        and counters.commands_ok == counters.commands_total
        and counters.controls_ok == counters.controls_total
    )
    summary = {
        "environments_requested": args.envs,
        "environments_completed": len([r for r in results if r["completed"]]),
        "environments_failed": len(failures),
        "commands_total": counters.commands_total,
        "commands_ok": counters.commands_ok,
        "commands_failed": counters.commands_total - counters.commands_ok,
        "controls_total": counters.controls_total,
        "controls_ok": counters.controls_ok,
        "command_execution_rate": (
            round(counters.commands_ok / counters.commands_total, 6)
            if counters.commands_total else 0.0
        ),
        "wall_s": round(wall, 1),
        "boot_s_mean": round(
            sum(r["boot_s"] for r in results) / len(results), 2
        ) if results else 0.0,
        "boot_s_max": round(max((r["boot_s"] for r in results), default=0), 2),
        "failures": [
            {"env": f["id"], "failed_checks": f["failed_checks"]}
            for f in failures
        ],
        "result": "PASS" if passed else "FAIL",
    }
    doc = {
        "meta": {
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "python": sys.version.split()[0],
            "uaeg_version": uaeg_version,
            "mcp_sdk": getattr(mcp_pkg, "__version__", "unknown"),
            "args": {
                "envs": args.envs, "concurrency": args.concurrency,
                "env_timeout": args.env_timeout,
            },
        },
        "summary": summary,
        "environments": sorted(results, key=lambda r: r["id"]),
    }
    if args.json:
        Path(args.json).write_text(json.dumps(doc, indent=2) + "\n")
        print(f"results written: {args.json}")

    print("=" * 72)
    print(f"environments : {summary['environments_completed']}/{args.envs} OK "
          f"({summary['environments_failed']} failed)")
    print(f"commands     : {counters.commands_ok}/{counters.commands_total} "
          f"executed by uaeg "
          f"({summary['command_execution_rate'] * 100:.2f}%)")
    print(f"controls     : {counters.controls_ok}/{counters.controls_total} "
          f"auth-isolation checks passed")
    print(f"wall clock   : {summary['wall_s']}s "
          f"(mean boot {summary['boot_s_mean']}s, max {summary['boot_s_max']}s)")
    print(f"RESULT       : {summary['result']}")
    if failures:
        print(f"evidence kept for post-mortem: {base}")
    return doc


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Simulate N isolated 'server × client via uaeg' "
                    "environments (internal network) and require 100% "
                    "command execution. Exit 0 = 100% success.",
    )
    default_base = os.environ.get("UAEG_FLEET_BASE") or tempfile.mkdtemp(
        prefix="uaeg-fleet-"
    )
    ap.add_argument("--envs", type=int, default=100,
                    help="number of virtual environments (default 100)")
    ap.add_argument("--concurrency", type=int, default=10,
                    help="simultaneously live environments (default 10)")
    ap.add_argument("--base-dir", default=default_base,
                    help="root dir for the isolated environments")
    ap.add_argument("--json", default=None,
                    help="write the full evidence JSON to this path")
    ap.add_argument("--env-timeout", type=float, default=300.0,
                    help="per-environment watchdog seconds (default 300)")
    ap.add_argument("--keep", action="store_true",
                    help="keep the environment dirs after a PASS")
    args = ap.parse_args()

    doc = asyncio.run(run_fleet(args))
    summary = doc["summary"]
    if summary["result"] == "PASS" and not args.keep:
        shutil.rmtree(args.base_dir, ignore_errors=True)
    return 0 if summary["result"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
