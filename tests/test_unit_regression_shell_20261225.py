"""Regression tests for the installer/updater defects fixed on 2026-12-25.

The shell blocks under test are extracted verbatim from the shipped scripts
and executed against temporary directories - nothing on the host is touched.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
INSTALL = (REPO / "install.sh").read_text(encoding="utf-8")
UPDATER = (REPO / "updater.sh").read_text(encoding="utf-8")


def _between(text: str, start: str, end: str) -> str:
    assert text.count(start) == 1, f"anchor not unique: {start!r}"
    begin = text.index(start)
    return text[begin : text.index(end, begin)]


def _bash(script: str, **kw) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "-c", "set -euo pipefail\n" + script],
        capture_output=True, text=True, timeout=30, **kw,
    )


# ----------------------------------------------------------------------
# post-upgrade state comparison
# ----------------------------------------------------------------------
def _state(keys=("k1",), jobs=5, sessions=5, exec_logs=20_050) -> dict:
    return {
        "keys": [{"key_id": k, "status": "active"} for k in keys],
        "quick_check": "ok",
        "counts": {"keys": len(keys), "jobs": jobs, "sessions": sessions,
                   "exec_logs": exec_logs},
        "effective": {},
    }


@pytest.mark.parametrize(
    ("after", "accepted"),
    [
        (_state(exec_logs=20_000, jobs=2, sessions=0), True),  # startup retention
        (_state(keys=("k1", "k2")), True),  # created during the upgrade
        (_state(keys=()), False),
        (_state(exec_logs=0), False),
        (_state(jobs=None), False),
    ],
)
def test_upgrade_verification_tolerates_retention_not_loss(tmp_path, after, accepted):
    code = _between(UPDATER, "before, after = json.load", "\nPY\n")
    before_file, after_file = tmp_path / "b.json", tmp_path / "a.json"
    before_file.write_text(json.dumps(_state()))
    after_file.write_text(json.dumps(after))
    proc = subprocess.run(
        [sys.executable, "-c", "import json, sys\n" + code, before_file, after_file],
        capture_output=True, text=True, timeout=30,
    )
    assert (proc.returncode == 0) is accepted, proc.stdout + proc.stderr


# ----------------------------------------------------------------------
# rollback survives a lost terminal
# ----------------------------------------------------------------------
def _on_exit_script(tmp_path: Path) -> str:
    block = _between(UPDATER, "on_exit() {", "# ----")
    return f"""set -euo pipefail
BACKUP_DIR='{tmp_path}'; BACKUP_MADE=1; ROLLED_BACK=0; MODE=upgrade; TMP_CLONE=''
perform_rollback() {{ echo "rolling back"; echo x >&2; sleep 0.3; echo more; touch '{tmp_path}/restored'; }}
{block}
touch '{tmp_path}/ready'
for _ in $(seq 100); do echo tick; sleep 0.05; done
"""


@pytest.mark.parametrize("how", ["closed-pipe", "hangup"])
def test_rollback_completes_after_disconnect(tmp_path, how):
    proc = subprocess.Popen(
        ["bash", "-c", _on_exit_script(tmp_path)],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, restore_signals=True,
    )
    try:
        deadline = time.monotonic() + 10
        while not (tmp_path / "ready").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        proc.stdout.close()
        if how == "hangup":
            proc.send_signal(signal.SIGHUP)
        assert proc.wait(timeout=15) == 2, "a rolled-back upgrade exits 2"
    finally:
        proc.kill()
    assert (tmp_path / "restored").exists()
    assert "more" in (tmp_path / "rollback.log").read_text()


# ----------------------------------------------------------------------
# install.sh: custom layouts
# ----------------------------------------------------------------------
def _dispatch(tmp_path: Path, given: str) -> subprocess.CompletedProcess:
    app = tmp_path / "app"
    app.mkdir(exist_ok=True)
    (app / ".uaeg-installed").touch()
    unit = tmp_path / "uaeg.service"
    unit.write_text(
        f"[Service]\nExecStart={app}/.venv/bin/uaeg serve\n"
        "Environment=UAEG_CONFIG=/srv/cfg/config.json\n"
        "Environment=UAEG_DATA_DIR=/srv/data\n"
    )
    block = _between(
        INSTALL, 'DISPATCH_UNIT_FILE="/etc/systemd', "# Service management"
    ).replace("/etc/systemd/system/${SERVICE_NAME}.service", str(unit))
    return _bash(
        f"""SERVICE_NAME=uaeg; SYSTEM_UAEG_BIN=/nonexistent
DATA_DIR=/var/lib/uaeg; CONFIG_DIR=/etc/uaeg; INSTALL_DIR='{app}'
DATA_DIR_GIVEN=0; CONFIG_DIR_GIVEN=0; INSTALL_DIR_GIVEN=0
{given}
{block}
echo "$DATA_DIR|$CONFIG_DIR" """
    )


def test_unnamed_directories_come_from_the_service_unit(tmp_path):
    proc = _dispatch(tmp_path, "")
    assert proc.stdout.strip() == "/srv/data|/srv/cfg", proc.stderr


def test_explicit_directories_win_over_the_service_unit(tmp_path):
    proc = _dispatch(tmp_path, "DATA_DIR=/mine; DATA_DIR_GIVEN=1")
    assert proc.stdout.strip() == "/mine|/srv/cfg", proc.stderr


def test_nested_data_dir_is_excluded_without_gnu_realpath(tmp_path):
    """BusyBox realpath has no --relative-to (Alpine)."""
    (tmp_path / "app/data").mkdir(parents=True)
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "realpath").write_text("#!/bin/sh\nexit 1\n")
    (fake / "realpath").chmod(0o755)
    block = _between(INSTALL, "PRUNE_EXCLUDES=()\n", '_prune_exclude "$DATA_DIR"')
    proc = _bash(
        f"""die() {{ echo "DIE $*"; exit 1; }}
INSTALL_DIR='{tmp_path}/app'
{block}
_prune_exclude '{tmp_path}/app/data'; _prune_exclude /etc/uaeg
printf '%s\\n' "${{PRUNE_EXCLUDES[@]}}" """,
        env={**os.environ, "PATH": f"{fake}:{os.environ['PATH']}"},
    )
    assert "./data/*" in proc.stdout, proc.stdout + proc.stderr


def test_uninstall_refuses_to_delete_nested_data(tmp_path):
    data = tmp_path / "app/data"
    data.mkdir(parents=True)
    (data / "uaeg.db").touch()
    script = tmp_path / "uninstall.sh"
    # The root check is irrelevant here: the refusal precedes every mutation.
    script.write_text(
        (REPO / "uninstall.sh").read_text().replace("$EUID -ne 0", "0 -ne 0")
    )
    proc = subprocess.run(
        ["bash", script, "--yes", "--install-dir", tmp_path / "app",
         "--data-dir", data, "--config-dir", tmp_path / "etc"],
        capture_output=True, text=True, timeout=30,
        env={**os.environ, "UAEG_UPGRADE_LOCK": str(tmp_path / "lock"),
             # defense in depth should the guard ever regress
             "PATH": _path_without_service_managers(tmp_path)},
    )
    assert proc.returncode == 1 and "inside the install dir" in proc.stderr
    assert (data / "uaeg.db").exists()


def _path_without_service_managers(tmp_path: Path) -> str:
    tools = tmp_path / "tools"
    tools.mkdir()
    for name in ("bash", "dirname", "mkdir", "readlink", "rm", "flock", "cat"):
        if found := shutil.which(name):
            (tools / name).symlink_to(found)
    return str(tools)


# ----------------------------------------------------------------------
# install.sh: signed source for `--version vX.Y.Z`
# ----------------------------------------------------------------------
def test_version_with_leading_v_is_normalized():
    block = _between(
        INSTALL, '  VERSION="${FETCH_VERSION:-', "  # v0.4.1: a standalone"
    )
    proc = _bash(f"FETCH_VERSION=v1.1.6; UAEG_RELEASE_VERSION=9\n{block}\necho $VERSION")
    assert proc.stdout.strip() == "1.1.6"


def test_manifest_of_another_release_is_refused(tmp_path):
    code = _between(INSTALL, "src_dir, version = Path(sys.argv[2])", "\nPY\n")
    manifest = tmp_path / "m.json"
    manifest.write_text(json.dumps({"version": "1.1.5", "assets": {}}))
    proc = subprocess.run(
        [sys.executable, "-c",
         "import hashlib, json, sys\nfrom pathlib import Path\n"
         "m = json.load(open(sys.argv[1], encoding='utf-8'))\n" + code,
         manifest, tmp_path, "1.1.6"],
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode != 0 and "v1.1.5" in proc.stderr
