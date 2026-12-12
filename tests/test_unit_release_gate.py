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
                 "contract tests", "installer", "os support"):
        assert must in names, f"required job missing: {must}"
