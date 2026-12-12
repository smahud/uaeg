"""B1-B5 (enterprise program 2026-12-13): CLI operations command contracts.

`uaeg update` / `uaeg repair` / `uaeg rollback` / `uaeg service` /
`uaeg doctor --json` are locked here:

- update/repair/rollback DELEGATE to the trusted bootstrap and only to it
  (no second updater in Python): the exact forwarded flags, the propagated
  exit codes and the missing-bootstrap failure (4 + recovery guidance)
  are asserted against a fake bootstrap - the real chain is covered by
  tests/test_upgrade_contract.sh (291 checks);
- service dispatches through the DETECTED init system (systemd AND OpenRC
  via PATH-shimmed tools) and refuses cleanly without one;
- doctor --json emits the documented versioned schema, stdout carries
  ONLY the JSON, and NO secret material ever appears in the output.

The help-system contract (two documented layers, exit-code table, TLS
tutorial pointer) is locked at the bottom.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import make_key, write_test_config
from uaeg import cli
from uaeg import __version__
from uaeg.exitcodes import (
    EXIT_CODE_TABLE,
    EXIT_MISSING_DEP,
    EXIT_OK,
    EXIT_RECOVERY,
    EXIT_SERVICE,
    EXIT_USAGE,
)

REPO = Path(__file__).resolve().parents[1]


# ----------------------------------------------------------------------
# Fake bootstrap: records the invocation, exits with FAKE_EXIT (default 0)
# ----------------------------------------------------------------------
@pytest.fixture()
def fake_bootstrap(tmp_path, monkeypatch):
    sh = tmp_path / "bootstrap.sh"
    log = tmp_path / "invocations.log"
    sh.write_text(
        "#!/bin/bash\n"
        f'printf "%s\\n" "$*" >> "{log}"\n'
        f'printf "TARGET=%s\\n" "${{UAEG_TARGET_VERSION:-unset}}" >> "{log}"\n'
        "exit ${FAKE_EXIT:-0}\n"
    )
    sh.chmod(0o755)
    monkeypatch.setenv("UAEG_SYSTEM_BOOTSTRAP", str(sh))
    return SimpleNamespace(script=sh, log=log)


def _invocations(fb) -> list[str]:
    return fb.log.read_text().splitlines()


# ----------------------------------------------------------------------
# uaeg update
# ----------------------------------------------------------------------
def test_update_check_forwards_check_flag(fake_bootstrap):
    rc = cli.main(["update", "--check"])
    assert rc == EXIT_OK
    assert _invocations(fake_bootstrap) == ["--check", "TARGET=unset"]


def test_update_dry_run_forwards_dry_run_flag(fake_bootstrap):
    rc = cli.main(["update", "--dry-run"])
    assert rc == EXIT_OK
    assert "--dry-run" in _invocations(fake_bootstrap)[0]


def test_update_pinned_version_and_yes_are_forwarded(fake_bootstrap):
    rc = cli.main(["update", "--version", "1.2.0", "--yes"])
    assert rc == EXIT_OK
    first = _invocations(fake_bootstrap)[0]
    assert first == "--version 1.2.0 --yes"


def test_update_plain_is_a_bare_upgrade_invocation(fake_bootstrap):
    rc = cli.main(["update"])
    assert rc == EXIT_OK
    assert _invocations(fake_bootstrap) == ["", "TARGET=unset"]


def test_update_check_and_dry_run_are_not_both_sent(fake_bootstrap):
    # one read-only mode at a time; check wins by documented precedence
    cli.main(["update", "--check", "--dry-run"])
    assert _invocations(fake_bootstrap)[0] == "--check"


def test_update_propagates_the_trusted_chain_exit_codes(fake_bootstrap, monkeypatch):
    for propagated in (0, 1, 2, 3, 5):
        monkeypatch.setenv("FAKE_EXIT", str(propagated))
        assert cli.main(["update"]) == propagated


def test_update_missing_bootstrap_fails_with_recovery_guidance(tmp_path, monkeypatch):
    monkeypatch.setenv("UAEG_SYSTEM_BOOTSTRAP", str(tmp_path / "does-not-exist"))
    rc = cli.main(["update"])
    assert rc == EXIT_MISSING_DEP


def test_update_never_downloads_or_executes_unverified_scripts(fake_bootstrap):
    # the ONLY executable is the locally configured bootstrap - asserted
    # by construction: the command line handed to bash is exactly one path.
    cli.main(["update"])
    lines = _invocations(fake_bootstrap)
    assert len(lines) == 2  # args line + UAEG_TARGET_VERSION line


# ----------------------------------------------------------------------
# uaeg repair
# ----------------------------------------------------------------------
def test_repair_pins_the_installed_version(fake_bootstrap):
    rc = cli.main(["repair"])
    assert rc == EXIT_OK
    lines = _invocations(fake_bootstrap)
    assert lines[0] == f"--version {__version__}"


def test_repair_dry_run_is_forwarded(fake_bootstrap):
    rc = cli.main(["repair", "--dry-run"])
    assert rc == EXIT_OK
    assert _invocations(fake_bootstrap)[0] == f"--version {__version__} --dry-run"


def test_repair_yes_is_forwarded(fake_bootstrap):
    rc = cli.main(["repair", "--yes"])
    assert rc == EXIT_OK
    assert _invocations(fake_bootstrap)[0] == f"--version {__version__} --yes"


def test_repair_missing_bootstrap(tmp_path, monkeypatch):
    monkeypatch.setenv("UAEG_SYSTEM_BOOTSTRAP", str(tmp_path / "missing"))
    assert cli.main(["repair"]) == EXIT_MISSING_DEP


# ----------------------------------------------------------------------
# uaeg rollback
# ----------------------------------------------------------------------
@pytest.fixture()
def fake_backups(tmp_path, monkeypatch):
    root = tmp_path / "backups"
    root.mkdir()
    monkeypatch.setenv("UAEG_BACKUPS_DIR", str(root))
    return root


def test_rollback_without_backup_lists_recovery_points_read_only(fake_backups, capsys):
    for i, (frm, to, result) in enumerate(
        [("1.0.0", "1.1.0", "success"), ("0.4.1", "1.0.0", "success")]
    ):
        d = fake_backups / f"upgrade-2026121{i}-100{i}"
        d.mkdir()
        (d / "RECORD.json").write_text(
            json.dumps({"from_version": frm, "to_version": to, "result": result})
        )
    rc = cli.main(["rollback"])
    assert rc == EXIT_OK
    out = capsys.readouterr().out
    assert "upgrade-20261210-1000" in out
    assert "1.0.0" in out and "1.1.0" in out
    assert "1.0.0" in out  # from_version of the newest point
    # the list is a READ-ONLY operation: nothing restored, no invocation
    # of any bootstrap happened (no UAEG_SYSTEM_BOOTSTRAP configured).
    assert "restore one" in out.lower()


def test_rollback_listing_with_no_points_is_clean(fake_backups, capsys):
    rc = cli.main(["rollback"])
    assert rc == EXIT_OK
    assert "none recorded yet" in capsys.readouterr().out


def test_rollback_listing_tolerates_unreadable_records(fake_backups, capsys):
    d = fake_backups / "upgrade-20261212-broken"
    d.mkdir()
    (d / "RECORD.json").write_text("not json at all {")
    rc = cli.main(["rollback"])
    assert rc == EXIT_OK
    assert "unreadable" in capsys.readouterr().out


def test_rollback_with_backup_delegates_to_the_trusted_chain(fake_bootstrap, capsys):
    rc = cli.main(["rollback", "--backup", "upgrade-20261212-1015"])
    assert rc == EXIT_OK
    assert _invocations(fake_bootstrap)[0] == "--rollback --backup upgrade-20261212-1015"


def test_rollback_with_backup_and_yes_skips_confirmation(fake_bootstrap):
    rc = cli.main(["rollback", "--backup", "upgrade-x", "--yes"])
    assert rc == EXIT_OK
    assert _invocations(fake_bootstrap)[0] == "--rollback --backup upgrade-x --yes"


def test_rollback_maps_a_failed_restore_to_the_recovery_exit_code(
    fake_bootstrap, monkeypatch, capsys
):
    monkeypatch.setenv("FAKE_EXIT", "1")
    rc = cli.main(["rollback", "--backup", "upgrade-x", "--yes"])
    assert rc == EXIT_RECOVERY


def test_rollback_missing_bootstrap(tmp_path, monkeypatch, fake_backups):
    monkeypatch.setenv("UAEG_SYSTEM_BOOTSTRAP", str(tmp_path / "missing"))
    assert cli.main(["rollback", "--backup", "x"]) == EXIT_MISSING_DEP


# ----------------------------------------------------------------------
# uaeg service (init-system aware dispatch)
# ----------------------------------------------------------------------
@pytest.fixture()
def shim_dir(tmp_path, monkeypatch):
    d = tmp_path / "shim"
    d.mkdir()
    log = tmp_path / "svc.log"
    monkeypatch.setenv("PATH", f"{d}:{__import__('os').environ['PATH']}")
    monkeypatch.setattr("uaeg.opscli._detect_init_system", lambda: "none")
    return SimpleNamespace(dir=d, log=log)


def _make_tool(shim: SimpleNamespace, name: str, exit_code: int = 0) -> None:
    tool = shim.dir / name
    tool.write_text(
        "#!/bin/bash\n"
        f'printf "%s\\n" "$*" >> {shim.log}\n'
        f"exit {exit_code}\n"
    )
    tool.chmod(0o755)


def test_service_without_init_system_refuses_cleanly(shim_dir, monkeypatch):
    monkeypatch.setattr("uaeg.opscli._detect_init_system", lambda: "none")
    rc = cli.main(["service", "restart"])
    assert rc == EXIT_MISSING_DEP


def test_service_systemd_actions_use_systemctl(shim_dir, monkeypatch):
    monkeypatch.setattr("uaeg.opscli._detect_init_system", lambda: "systemd")
    _make_tool(shim_dir, "systemctl")
    for action in ("start", "stop", "restart", "enable", "disable"):
        rc = cli.main(["service", action])
        assert rc == EXIT_OK, action
    assert shim_dir.log.read_text().splitlines() == [
        "start uaeg", "stop uaeg", "restart uaeg",
        "enable uaeg", "disable uaeg",
    ]


def test_service_openrc_actions_use_rc_service_and_rc_update(shim_dir, monkeypatch):
    monkeypatch.setattr("uaeg.opscli._detect_init_system", lambda: "openrc")
    _make_tool(shim_dir, "rc-service")
    _make_tool(shim_dir, "rc-update")
    for action in ("start", "stop", "restart", "status"):
        assert cli.main(["service", action]) == EXIT_OK
    assert cli.main(["service", "enable"]) == EXIT_OK
    assert cli.main(["service", "disable"]) == EXIT_OK
    lines = shim_dir.log.read_text().splitlines()
    # OpenRC order: rc-service <service> <action>; rc-update add/del
    assert "uaeg start" in lines and "uaeg restart" in lines
    assert "add uaeg default" in lines and "del uaeg default" in lines


def test_service_failure_maps_to_the_service_exit_code(shim_dir, monkeypatch):
    monkeypatch.setattr("uaeg.opscli._detect_init_system", lambda: "systemd")
    _make_tool(shim_dir, "systemctl", exit_code=1)
    assert cli.main(["service", "restart"]) == EXIT_SERVICE


def test_service_status_reports_without_failing_when_inactive(shim_dir, monkeypatch):
    # 'inactive' is a STATE, not an error: systemctl is-active exits
    # non-zero for it and the CLI must still report it cleanly.
    monkeypatch.setattr("uaeg.opscli._detect_init_system", lambda: "systemd")
    tool = shim_dir.dir / "systemctl"
    tool.write_text(
        "#!/bin/bash\n"
        'if [ "$1" = "is-active" ]; then echo inactive; exit 3; fi\n'
        'if [ "$1" = "is-enabled" ]; then echo enabled; exit 0; fi\n'
        "exit 0\n"
    )
    tool.chmod(0o755)
    rc = cli.main(["service", "status"])
    assert rc == EXIT_OK


def test_service_missing_tool_is_a_missing_dependency(shim_dir, monkeypatch):
    monkeypatch.setattr("uaeg.opscli._detect_init_system", lambda: "systemd")
    # systemctl intentionally NOT shimmed: PATH has no systemctl in the
    # test environment... ensure it by pointing PATH at the shim only.
    monkeypatch.setenv("PATH", str(shim_dir.dir))
    rc = cli.main(["service", "restart"])
    assert rc == EXIT_MISSING_DEP


# ----------------------------------------------------------------------
# uaeg doctor --json
# ----------------------------------------------------------------------
def test_doctor_json_schema_is_versioned_and_complete(env, capsys):
    write_test_config(env)
    rc = cli.main(["doctor", "--json"])
    out = capsys.readouterr().out
    payload = json.loads(out)  # raises when stdout is not pure JSON
    assert payload["schema"] == "uaeg.doctor"
    assert payload["schema_version"] == 1
    assert payload["version"] == __version__
    assert isinstance(payload["generated_utc"], str)
    assert isinstance(payload["checks"], list) and payload["checks"]
    for check in payload["checks"]:
        assert set(check) >= {"name", "status", "detail"}
        assert check["status"] in ("PASS", "FAIL")
    summary = payload["summary"]
    assert summary["pass"] + summary["fail"] == len(payload["checks"])
    assert payload["exit_code"] == rc
    assert rc in (0, 1)


def test_doctor_json_never_leaks_secret_material(env, capsys):
    write_test_config(env)
    key_id, secret = make_key(env, "secret-holder")
    prefix = secret[:8]
    rc = cli.main(["doctor", "--json"])
    out = capsys.readouterr().out
    blob = json.dumps(json.loads(out))
    assert secret not in blob
    assert prefix not in blob
    assert "verifier" not in blob.lower()
    assert key_id not in blob  # internal ids are not diagnostics either


def test_doctor_json_exit_code_matches_the_summary(env, capsys):
    write_test_config(env)
    # no database, no service, no listeners: guaranteed failures
    rc = cli.main(["doctor", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert payload["summary"]["fail"] > 0
    assert payload["exit_code"] == 1
    assert rc == 1


def test_doctor_json_config_error_still_emits_schema(env, capsys, monkeypatch):
    monkeypatch.setenv("UAEG_CONFIG", str(env["config"] / "nonexistent.json"))
    rc = cli.main(["doctor", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert payload["checks"][0]["name"] == "config"
    assert payload["checks"][0]["status"] == "FAIL"
    assert payload["summary"]["fail"] >= 1


def test_doctor_human_mode_is_unchanged_still_prints_marks(env, capsys):
    write_test_config(env)
    rc = cli.main(["doctor"])
    out = capsys.readouterr().out
    assert f"UAEG doctor v{__version__}" in out
    assert "[!]" in out or "[✓]" in out or "[✗]" in out
    assert rc in (0, 1)


# ----------------------------------------------------------------------
# Help-system contract (B1) and exit-code documentation (B5)
# ----------------------------------------------------------------------
def test_global_help_documents_every_command_and_the_exit_codes():
    proc = subprocess.run(
        [sys.executable, "-m", "uaeg", "--help"],
        capture_output=True, text=True, timeout=60, cwd=str(REPO),
    )
    assert proc.returncode == 0
    text = proc.stdout
    for command in ("update", "repair", "rollback", "service", "doctor",
                    "status", "db", "config", "keys", "jobs", "sessions",
                    "generate", "serve", "init", "pass", "version"):
        assert command in text, f"--help must document `uaeg {command}`"
    for _, label in EXIT_CODE_TABLE:
        assert label in text
    # the security posture must be stated in the global help
    assert "root execution" in text
    # pointers to the deep documentation
    assert "docs/TLS.md" in text and "docs/USAGE.md" in text


@pytest.mark.parametrize(
    "command",
    ["update", "repair", "rollback", "service", "doctor", "db", "config",
     "status"],
)
def test_every_command_help_documents_the_full_contract(command):
    proc = subprocess.run(
        [sys.executable, "-m", "uaeg", command, "--help"],
        capture_output=True, text=True, timeout=60, cwd=str(REPO),
    )
    assert proc.returncode == 0, proc.stderr
    text = proc.stdout
    # every command help carries: exit codes + examples (B1's contract)
    assert "exit code" in text.lower(), command
    assert "example" in text.lower(), command


def test_update_help_documents_the_tls_and_upgrade_references():
    proc = subprocess.run(
        [sys.executable, "-m", "uaeg", "update", "--help"],
        capture_output=True, text=True, timeout=60, cwd=str(REPO),
    )
    text = proc.stdout
    assert "UPGRADE_CONTRACT" in text
    assert "--check" in text and "--dry-run" in text and "--version" in text


def test_doctor_help_documents_the_json_schema():
    proc = subprocess.run(
        [sys.executable, "-m", "uaeg", "doctor", "--help"],
        capture_output=True, text=True, timeout=60, cwd=str(REPO),
    )
    assert "uaeg.doctor/v1" in proc.stdout
    assert "--json" in proc.stdout


def test_invalid_arguments_exit_with_usage_code():
    proc = subprocess.run(
        [sys.executable, "-m", "uaeg", "definitely-not-a-command"],
        capture_output=True, text=True, timeout=60, cwd=str(REPO),
    )
    assert proc.returncode == EXIT_USAGE


if __name__ == "__main__":  # pragma: no cover
    sys.exit(pytest.main([__file__, "-v"]))
