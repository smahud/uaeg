"""Enterprise re-audit CLI fixes (2026-12-13, second hardening round).

Locks the operator-lifecycle corrections from the enterprise re-audit:

- F1: `uaeg service status` on OpenRC reports a STOPPED service as a STATE
  (exit 0) instead of an execution failure (exit 8) - parity with systemd.
- F2: the rollback listing no longer claims a bare `uaeg rollback` restores
  anything, and `rollback --help` no longer mentions a non-existent
  `--dry-run` flag.
- F4: a missing systemctl during a status query is EXIT_MISSING_DEP (4),
  not EXIT_SERVICE (8) - the module's own stated rule.
- F5: the "backup remains on disk" note is not printed when the bootstrap
  itself was missing (nothing was attempted).
- F7: UAEG_SERVICE_NAME is honored by `uaeg status`/`doctor` state queries.
- F9: `uaeg status` survives a corrupt database without a traceback.
"""

from __future__ import annotations

import json
import os
from types import SimpleNamespace

import pytest

from conftest import write_test_config
from uaeg import cli
from uaeg.exitcodes import EXIT_MISSING_DEP, EXIT_OK


# ----------------------------------------------------------------------
# Shared PATH-shim harness (mirrors test_unit_cli_ops.py)
# ----------------------------------------------------------------------
@pytest.fixture()
def shim_dir(tmp_path, monkeypatch):
    d = tmp_path / "shims"
    d.mkdir()
    monkeypatch.setenv("PATH", f"{d}:{os.environ['PATH']}")
    return SimpleNamespace(dir=d)


def _write_shim(shim: SimpleNamespace, name: str, body: str) -> None:
    tool = shim.dir / name
    tool.write_text("#!/bin/bash\n" + body)
    tool.chmod(0o755)


# ----------------------------------------------------------------------
# F1: OpenRC service status - inactive is a STATE, not a failure
# ----------------------------------------------------------------------
def test_service_status_openrc_stopped_is_a_state_not_a_failure(shim_dir, monkeypatch, capsys):
    """rc-service exits 3 for a stopped service; the CLI must report the
    state and exit 0 exactly like the systemd branch does for 'inactive'."""
    monkeypatch.setattr("uaeg.opscli._detect_init_system", lambda: "openrc")
    _write_shim(
        shim_dir, "rc-service",
        'if [ "$2" = "status" ]; then echo " * status: stopped"; exit 3; fi\n'
        "exit 0\n",
    )
    _write_shim(shim_dir, "rc-update", 'case "$1" in show) echo ""; exit 0;; esac\nexit 0\n')
    rc = cli.main(["service", "status"])
    out = capsys.readouterr().out
    assert rc == EXIT_OK, "a stopped OpenRC service is a state, not an execution failure"
    assert "stopped" in out


def test_service_status_openrc_crashed_is_reported_as_state(shim_dir, monkeypatch, capsys):
    monkeypatch.setattr("uaeg.opscli._detect_init_system", lambda: "openrc")
    _write_shim(
        shim_dir, "rc-service",
        'if [ "$2" = "status" ]; then echo " * status: crashed"; exit 4; fi\n'
        "exit 0\n",
    )
    _write_shim(shim_dir, "rc-update", 'case "$1" in show) echo ""; exit 0;; esac\nexit 0\n')
    rc = cli.main(["service", "status"])
    out = capsys.readouterr().out
    assert rc == EXIT_OK
    assert "crashed" in out


def test_service_status_openrc_active_exits_ok(shim_dir, monkeypatch, capsys):
    monkeypatch.setattr("uaeg.opscli._detect_init_system", lambda: "openrc")
    _write_shim(
        shim_dir, "rc-service",
        'if [ "$2" = "status" ]; then echo " * status: started"; exit 0; fi\n'
        "exit 0\n",
    )
    _write_shim(shim_dir, "rc-update", 'case "$1" in show) echo "uaeg | default"; exit 0;; esac\nexit 0\n')
    rc = cli.main(["service", "status"])
    out = capsys.readouterr().out
    assert rc == EXIT_OK
    assert "active" in out


def test_service_status_openrc_reports_boot_enablement(shim_dir, monkeypatch, capsys):
    monkeypatch.setattr("uaeg.opscli._detect_init_system", lambda: "openrc")
    _write_shim(
        shim_dir, "rc-service",
        'if [ "$2" = "status" ]; then echo " * status: stopped"; exit 3; fi\n'
        "exit 0\n",
    )
    _write_shim(
        shim_dir, "rc-update",
        'case "$1" in show) echo "uaeg | default"; exit 0;; esac\nexit 0\n',
    )
    rc = cli.main(["service", "status"])
    out = capsys.readouterr().out
    assert rc == EXIT_OK
    assert "enabled" in out  # parity with the systemd branch's boot line


def test_service_status_openrc_missing_rc_service_is_missing_dep(shim_dir, monkeypatch):
    monkeypatch.setattr("uaeg.opscli._detect_init_system", lambda: "openrc")
    # rc-service deliberately NOT shimmed; PATH reduced to the shim dir only
    monkeypatch.setenv("PATH", str(shim_dir.dir))
    rc = cli.main(["service", "status"])
    assert rc == EXIT_MISSING_DEP


def test_service_status_exit_semantics_match_across_init_systems(shim_dir, monkeypatch):
    """F3: identical host states must produce identical exit codes on both
    init systems: a merely-not-running service exits 0 everywhere."""
    # systemd inactive
    monkeypatch.setattr("uaeg.opscli._detect_init_system", lambda: "systemd")
    _write_shim(
        shim_dir, "systemctl",
        'if [ "$1" = "is-active" ]; then echo inactive; exit 3; fi\n'
        'if [ "$1" = "is-enabled" ]; then echo enabled; exit 0; fi\n'
        "exit 0\n",
    )
    rc_systemd = cli.main(["service", "status"])
    # openrc stopped
    monkeypatch.setattr("uaeg.opscli._detect_init_system", lambda: "openrc")
    _write_shim(
        shim_dir, "rc-service",
        'if [ "$2" = "status" ]; then echo " * status: stopped"; exit 3; fi\n'
        "exit 0\n",
    )
    _write_shim(shim_dir, "rc-update", 'case "$1" in show) echo ""; exit 0;; esac\nexit 0\n')
    rc_openrc = cli.main(["service", "status"])
    assert rc_systemd == rc_openrc == EXIT_OK


def test_service_status_systemd_failed_state_still_exits_ok(shim_dir, monkeypatch, capsys):
    monkeypatch.setattr("uaeg.opscli._detect_init_system", lambda: "systemd")
    _write_shim(
        shim_dir, "systemctl",
        'if [ "$1" = "is-active" ]; then echo failed; exit 1; fi\n'
        'if [ "$1" = "is-enabled" ]; then echo enabled; exit 0; fi\n'
        "exit 0\n",
    )
    rc = cli.main(["service", "status"])
    out = capsys.readouterr().out
    assert rc == EXIT_OK
    assert "failed" in out


# ----------------------------------------------------------------------
# F4: missing systemctl during status is a MISSING DEPENDENCY
# ----------------------------------------------------------------------
def test_service_status_systemd_missing_tool_is_missing_dep(shim_dir, monkeypatch):
    monkeypatch.setattr("uaeg.opscli._detect_init_system", lambda: "systemd")
    monkeypatch.setenv("PATH", str(shim_dir.dir))  # no systemctl anywhere
    rc = cli.main(["service", "status"])
    assert rc == EXIT_MISSING_DEP


# ----------------------------------------------------------------------
# F2: rollback listing / help must not mislead
# ----------------------------------------------------------------------
@pytest.fixture()
def fake_backups(tmp_path, monkeypatch):
    root = tmp_path / "backups"
    (root / "upgrade-20261210-0900").mkdir(parents=True)
    (root / "upgrade-20261210-0900" / "RECORD.json").write_text(
        json.dumps({"from_version": "1.0.0", "to_version": "1.1.0", "result": "success"})
    )
    monkeypatch.setenv("UAEG_BACKUPS_DIR", str(root))
    return root


def test_rollback_listing_does_not_claim_bare_rollback_restores(fake_backups, capsys):
    rc = cli.main(["rollback"])
    out = capsys.readouterr().out
    assert rc == EXIT_OK
    # the misleading "latest without naming it" hint is GONE
    assert "the latest recovery point without naming it" not in out
    # the truthful statement is present
    assert "restores nothing" in out
    # and the explicit-id instruction remains
    assert "--backup upgrade-20261210-0900" in out


def test_rollback_help_has_no_dry_run_flag_and_no_latest_default(capsys):
    with pytest.raises(SystemExit):
        cli.main(["rollback", "--help"])
    out = capsys.readouterr().out
    assert "--dry-run" not in out
    assert "latest recovery point when --backup is given" not in out
    assert "never restores" in out


def test_rollback_missing_bootstrap_does_not_print_restore_note(tmp_path, monkeypatch, fake_backups, capsys):
    """F5: exit 4 means the bootstrap was missing - no restore ran, so the
    'the full backup remains stored' note must not appear."""
    monkeypatch.setenv("UAEG_SYSTEM_BOOTSTRAP", str(tmp_path / "does-not-exist.sh"))
    rc = cli.main(["rollback", "--backup", "upgrade-20261210-0900"])
    err = capsys.readouterr().err
    assert rc == EXIT_MISSING_DEP
    assert "full backup remains" not in err


# ----------------------------------------------------------------------
# F7: UAEG_SERVICE_NAME honored by the status/doctor state query
# ----------------------------------------------------------------------
def test_service_state_honors_custom_service_name(shim_dir, monkeypatch):
    _write_shim(
        shim_dir, "systemctl",
        'if [ "$2" = "custom-unit" ]; then echo active; exit 0; fi\n'
        'echo inactive; exit 3\n',
    )
    monkeypatch.setattr("uaeg.cli._detect_init_system", lambda: "systemd")
    monkeypatch.setenv("UAEG_SERVICE_NAME", "custom-unit")
    assert cli._service_state() == "active"
    # and the default name still queries 'uaeg'
    monkeypatch.delenv("UAEG_SERVICE_NAME")
    assert cli._service_state() == "inactive"


def test_service_state_openrc_honors_custom_service_name(shim_dir, monkeypatch):
    _write_shim(
        shim_dir, "rc-service",
        'if [ "$1" = "custom-unit" ] && [ "$2" = "status" ]; then echo " * status: started"; exit 0; fi\n'
        'echo " * status: stopped"; exit 3\n',
    )
    monkeypatch.setattr("uaeg.cli._detect_init_system", lambda: "openrc")
    monkeypatch.setenv("UAEG_SERVICE_NAME", "custom-unit")
    assert cli._service_state() == "active"


# ----------------------------------------------------------------------
# F9: uaeg status survives a corrupt database
# ----------------------------------------------------------------------
def test_status_survives_corrupt_database(env, capsys, monkeypatch):
    write_test_config(env)
    db = env["data"] / "uaeg.db"
    db.write_bytes(b"this is not a sqlite database at all" * 64)
    # status probes a free port that is NOT listening -> exit 1, but it must
    # not crash with a traceback and must still print the snapshot.
    monkeypatch.setattr("uaeg.cli._service_state", lambda: "unavailable")
    rc = cli.main(["status"])
    out = capsys.readouterr().out
    assert rc in (0, 1)
    assert "database" in out
    assert "Traceback" not in out


# ----------------------------------------------------------------------
# Exit-code contract documentation (F5/F1 notes in exitcodes.py)
# ----------------------------------------------------------------------
def test_exitcodes_module_documents_the_status_and_rollback_semantics():
    from uaeg import exitcodes

    doc = exitcodes.__doc__
    assert "service status" in doc
    assert "EXIT_RECOVERY (10)" in doc
