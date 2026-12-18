"""E2E: the 100-virtual-environment fleet simulation (reliability gate).

Closed 2026-12-18: every prior e2e suite verifies ONE server × ONE client
at a time. Production reality is a fleet: many independent
"operator VPS × hosted agent" pairs, each an isolated uaeg deployment
(own config, data store, TLS certificate, agent key), connected at the
same time over an internal network. This suite runs the fleet simulation
harness (``scripts/fleet_simulation.py``) exactly as CI/operators do:

  - 100 fully isolated virtual environments, each a REAL ``uaeg serve``
    process on its own loopback TCP ports with its own self-signed TLS
    certificate, SQLite store and generated agent key;
  - the client side is the OFFICIAL MCP SDK client (``ClientSession`` over
    Streamable HTTP, bearer-authenticated) — the exact stack a hosted
    agent platform runs;
  - every environment executes the full command battery: initialize,
    tools/list, server_info, shell_exec semantics (stdout/stderr/exit
    codes/env injection/cwd/timeout kill), the complete background-job
    lifecycle, the complete PTY lifecycle, client reconnect, two
    CONCURRENT clients on one server, and fail-closed auth-isolation
    controls (no credential / foreign key / garbage key -> 401).

The acceptance criterion is 100%: every environment completes, every
command is executed successfully by uaeg, every control behaves
fail-closed. A single failure anywhere fails CI.

Parameters are env-overridable (UAEG_FLEET_ENVS / UAEG_FLEET_CONCURRENCY /
UAEG_FLEET_ENV_TIMEOUT / UAEG_FLEET_WALL_TIMEOUT) so operators can run a
larger fleet locally without editing the file.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

ENVS = int(os.environ.get("UAEG_FLEET_ENVS", "100"))
CONCURRENCY = int(os.environ.get("UAEG_FLEET_CONCURRENCY", "10"))
PER_ENV_TIMEOUT = float(os.environ.get("UAEG_FLEET_ENV_TIMEOUT", "300"))
WALL_TIMEOUT = int(os.environ.get("UAEG_FLEET_WALL_TIMEOUT", "1800"))


def test_fleet_simulation_100_virtual_environments(tmp_path):
    """100 isolated server×client environments via uaeg; 100% execution."""
    out = tmp_path / "fleet-results.json"
    base = tmp_path / "fleet"
    cmd = [
        sys.executable, str(REPO / "scripts" / "fleet_simulation.py"),
        "--envs", str(ENVS),
        "--concurrency", str(CONCURRENCY),
        "--env-timeout", str(PER_ENV_TIMEOUT),
        "--base-dir", str(base),
        "--json", str(out),
    ]
    proc = subprocess.run(
        cmd, capture_output=True, text=True,
        timeout=WALL_TIMEOUT, cwd=str(REPO),
    )
    tail = (proc.stdout or "").splitlines()[-25:]
    if tail:
        print("\n".join(tail))
    if proc.stderr:
        print(proc.stderr[-2000:])
    assert proc.returncode == 0, (
        f"fleet simulation failed (rc={proc.returncode}); "
        f"harness output tail:\n" + "\n".join(tail)
    )

    data = json.loads(out.read_text())
    s = data["summary"]

    # The exact acceptance the fleet gate encodes — 100% or fail:
    assert s["environments_requested"] == ENVS
    assert s["environments_completed"] == ENVS, (
        f"only {s['environments_completed']}/{ENVS} environments completed: "
        f"{s['failures']}"
    )
    assert s["environments_failed"] == 0, f"failed environments: {s['failures']}"
    assert s["commands_total"] > 0, "no commands were executed at all"
    assert s["commands_ok"] == s["commands_total"], (
        f"command execution below 100%: "
        f"{s['commands_ok']}/{s['commands_total']} ok"
        f" ({s['command_execution_rate'] * 100:.2f}%)"
    )
    assert s["controls_ok"] == s["controls_total"], (
        f"auth-isolation controls below 100%: "
        f"{s['controls_ok']}/{s['controls_total']}"
    )
    assert s["command_execution_rate"] == 1.0
    assert s["result"] == "PASS"
    print(
        f"fleet simulation: {s['environments_completed']} environments, "
        f"{s['commands_ok']}/{s['commands_total']} commands (100%), "
        f"{s['controls_ok']}/{s['controls_total']} controls, "
        f"wall {s['wall_s']}s"
    )
