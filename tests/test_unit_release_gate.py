"""R-08 (re-audit 2026-12-13): release gate negative-test matrix.

A release used to be authorized by a SINGLE successful check-run. The gate
(``release/verify_release_gate.py``, wired into ``release.yml``) must
accept ONLY a completed, successful run of the required "CI" workflow on
the EXACT release SHA in which EVERY required job is present and
successful. The seven mandated rejection scenarios plus the acceptance
case are locked here against pure, fabricated API payloads - no network.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
GATE_PATH = REPO / "release" / "verify_release_gate.py"

_spec = importlib.util.spec_from_file_location("verify_release_gate", GATE_PATH)
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)

SHA = "a" * 40
OTHER_SHA = "b" * 40

JOBS_OK: list[dict[str, Any]] = [
    {"name": name, "status": "completed", "conclusion": "success"}
    for name in gate.REQUIRED_JOBS
]


def _run(
    run_id: int = 1,
    sha: str = SHA,
    status: str = "completed",
    conclusion: str = "success",
    name: str = "CI",
    path: str = ".github/workflows/ci.yml",
) -> dict[str, Any]:
    return {
        "id": run_id,
        "name": name,
        "path": path,
        "head_sha": sha,
        "status": status,
        "conclusion": conclusion,
    }


def test_gate_rejects_when_no_ci_run_exists():
    accepted, reason = gate.evaluate_gate([], {}, SHA)
    assert not accepted and "no 'CI' workflow run exists" in reason


def test_gate_rejects_single_success_with_one_failed_job():
    jobs = list(JOBS_OK)
    jobs[0] = {**jobs[0], "conclusion": "failure"}
    accepted, reason = gate.evaluate_gate([_run()], {1: jobs}, SHA)
    assert not accepted and gate.REQUIRED_JOBS[0] in reason


def test_gate_rejects_success_with_a_missing_required_job():
    jobs = [j for j in JOBS_OK if j["name"] != gate.REQUIRED_JOBS[-1]]
    accepted, reason = gate.evaluate_gate([_run()], {1: jobs}, SHA)
    assert not accepted and "did not run" in reason


def test_gate_rejects_in_progress_ci():
    accepted, reason = gate.evaluate_gate([_run(status="in_progress")], {1: []}, SHA)
    assert not accepted and "in_progress" in reason


def test_gate_rejects_cancelled_ci():
    accepted, reason = gate.evaluate_gate(
        [_run(conclusion="cancelled")], {1: JOBS_OK}, SHA
    )
    assert not accepted and "cancelled" in reason


def test_gate_rejects_success_on_a_different_sha():
    accepted, reason = gate.evaluate_gate([_run(sha=OTHER_SHA)], {1: JOBS_OK}, SHA)
    assert not accepted and "no 'CI' workflow run exists" in reason


def test_gate_accepts_all_required_jobs_successful_on_the_exact_sha():
    accepted, reason = gate.evaluate_gate([_run()], {1: JOBS_OK}, SHA)
    assert accepted and "release gate passed" in reason


def test_gate_ignores_runs_of_other_workflows_entirely():
    runs = [_run(name="Release", path=".github/workflows/release.yml")]
    accepted, _ = gate.evaluate_gate(runs, {1: JOBS_OK}, SHA)
    assert not accepted


def test_gate_rejects_a_job_reported_incomplete_even_in_a_successful_run():
    jobs = [
        {**j, "status": "in_progress"} if i == 2 else j
        for i, j in enumerate(JOBS_OK)
    ]
    accepted, reason = gate.evaluate_gate([_run()], {1: jobs}, SHA)
    assert not accepted and "is in_progress" in reason


def test_gate_requires_the_exact_workflow_path():
    accepted, _ = gate.evaluate_gate(
        [_run(path=".github/workflows/some-other-ci.yml")], {1: JOBS_OK}, SHA
    )
    assert not accepted


def test_gate_job_name_matching_is_case_and_space_insensitive():
    jobs = [
        {**j, "name": j["name"].upper().replace(" ", "  ")} for j in JOBS_OK
    ]
    accepted, _ = gate.evaluate_gate([_run()], {1: jobs}, SHA)
    assert accepted


def test_gate_required_job_set_covers_the_full_matrix_and_quality_gates():
    names = " ".join(gate.REQUIRED_JOBS).lower()
    for must in ("3.11", "3.12", "3.13", "shellcheck", "ruff", "pip-audit",
                 "contract tests", "installer", "os support",
                 "secret scanning", "sbom"):
        assert must in names, f"required job missing: {must}"


def test_gate_required_jobs_match_the_ci_workflow_job_names():
    # A5 lockstep: every required job name must exist verbatim (after
    # normalization) as a job display name in .github/workflows/ci.yml,
    # and vice versa for the quality gates - otherwise the gate rejects
    # every release (missing job) or silently skips a real CI job.
    import re
    from pathlib import Path

    ci = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yml"
    text = ci.read_text(encoding="utf-8")
    job_names = re.findall(r"^\s*name:\s*(.+)$", text, re.M)
    # Matrix expressions (${{ ... }}) become the concrete version the API
    # reports at run time; 'uaeg-sbom' is an artifact name, not a job name.
    norm = {
        re.sub(r"\$\{\{.*?\}\}", "X", n).strip().lower()
        for n in job_names
        if "matrix" in n or "(" in n
    }
    for required in gate.REQUIRED_JOBS:
        expected = (
            required.replace("3.11", "X").replace("3.12", "X").replace("3.13", "X")
        )
        assert expected.lower() in norm, (
            f"required job {required!r} is not a job name in ci.yml "
            f"(after matrix substitution)"
        )


# ======================================================================
# Authoritative-latest-run semantics (enterprise program 2026-12-13)
#
# Several runs can exist for one SHA (push + pull_request triggers, an
# operator re-run, a second invocation). The gate must judge ONLY the
# LATEST run: a rerun that turned red must block (stale green must never
# authorize), a rerun that turned green must release (the older red is
# superseded). These scenarios were previously missing entirely.
# ======================================================================
def test_gate_rejects_a_single_failed_run():
    accepted, reason = gate.evaluate_gate(
        [_run(conclusion="failure")], {1: JOBS_OK}, SHA
    )
    assert not accepted and "failure" in reason


def test_gate_accepts_rerun_older_failed_newer_successful():
    # The re-run superseded the failure: the authoritative latest run is
    # green, and every required job ran on IT (not on the failed one).
    runs = [
        _run(run_id=101, conclusion="failure"),
        _run(run_id=102, conclusion="success"),
    ]
    accepted, reason = gate.evaluate_gate(runs, {102: JOBS_OK}, SHA)
    assert accepted, reason
    assert "102" in reason and "1 older run(s) superseded" in reason


def test_gate_rejects_older_successful_newer_failed():
    # The critical inversion: a stale green run must NEVER authorize a
    # release over a newer red one.
    runs = [
        _run(run_id=101, conclusion="success"),
        _run(run_id=102, conclusion="failure"),
    ]
    accepted, reason = gate.evaluate_gate(runs, {101: JOBS_OK}, SHA)
    assert not accepted
    assert "102" in reason and "authoritative latest run" in reason


def test_gate_rejects_newer_in_progress_even_with_older_success():
    runs = [
        _run(run_id=101, conclusion="success"),
        _run(run_id=102, status="in_progress", conclusion=None),
    ]
    accepted, reason = gate.evaluate_gate(runs, {101: JOBS_OK}, SHA)
    assert not accepted
    assert "102" in reason and "in_progress" in reason


def test_gate_rejects_newer_queued_run():
    runs = [
        _run(run_id=101, conclusion="success"),
        _run(run_id=102, status="queued", conclusion=None),
    ]
    accepted, reason = gate.evaluate_gate(runs, {101: JOBS_OK}, SHA)
    assert not accepted and "queued" in reason


def test_gate_jobs_are_verified_on_the_authoritative_run_only():
    # A complete green job set on the OLDER run does not satisfy the gate
    # when the newer authoritative run lacks a required job.
    runs = [
        _run(run_id=101, conclusion="success"),
        _run(run_id=102, conclusion="success"),
    ]
    short = [j for j in JOBS_OK if j["name"] != gate.REQUIRED_JOBS[-1]]
    accepted, reason = gate.evaluate_gate(runs, {101: JOBS_OK, 102: short}, SHA)
    assert not accepted
    assert "102" in reason and "did not run" in reason


def test_gate_rerun_of_the_same_run_id_uses_the_updated_state():
    # GitHub re-runs update the run object in place: the API reports the
    # CURRENT state. A payload where the single run is again in_progress
    # (a re-run underway) must be rejected, even though the same run id
    # previously completed successfully.
    accepted, reason = gate.evaluate_gate(
        [_run(status="in_progress", conclusion=None)], {1: []}, SHA
    )
    assert not accepted and "in_progress" in reason


def test_gate_cancelled_rerun_beats_older_success():
    runs = [
        _run(run_id=101, conclusion="success"),
        _run(run_id=102, conclusion="cancelled"),
    ]
    accepted, reason = gate.evaluate_gate(runs, {101: JOBS_OK}, SHA)
    assert not accepted
    assert "102" in reason and "cancelled" in reason


def test_gate_latest_run_selection_is_not_list_order_dependent():
    # The newest run must be identified by run id, not by list position.
    runs = [
        _run(run_id=102, conclusion="failure"),   # newest, listed FIRST
        _run(run_id=101, conclusion="success"),
    ]
    accepted, reason = gate.evaluate_gate(runs, {101: JOBS_OK}, SHA)
    assert not accepted
    assert "102" in reason


if __name__ == "__main__":  # pragma: no cover
    import sys

    import pytest

    sys.exit(pytest.main([__file__, "-v"]))
