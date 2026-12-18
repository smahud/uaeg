#!/usr/bin/env python3
"""Release gate (R-08, re-audit 2026-12-13): a release may only be published
from a commit whose COMPLETE required CI workflow passed on that EXACT SHA.

The previous inline gate in release.yml counted successful check-runs and
accepted the release if AT LEAST ONE existed - a single green job (e.g. a
lint pass) authorized publishing code whose test matrix had failed or never
ran. This module makes the gate strict, explicit and unit-testable:

  1. identify the required workflow (name "CI", .github/workflows/ci.yml);
  2. find a run of that workflow whose head_sha IS the release SHA;
  3. require that run to be completed AND successful (no in-progress,
     cancelled, failed or stale runs);
  4. enumerate the run's jobs and require EVERY required job to be present,
     completed and successful - a missing job is a rejection (the matrix
     did not run), never a pass;
  5. accept only when all of the above hold.

Usage (workflow):
    GH_TOKEN=... python3 release/verify_release_gate.py <repo> <sha>
Exit codes: 0 = gate passed, 1 = rejected (message on stderr).
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any, Callable

#: Workflow identity: the gate only trusts runs of THIS workflow.
REQUIRED_WORKFLOW_NAME = "CI"
REQUIRED_WORKFLOW_PATH = ".github/workflows/ci.yml"

#: The complete required job set of the CI workflow (display names as the
#: Actions API reports them). A required job that did not run on the SHA is
#: a REJECTION - the release gate cannot be satisfied by a subset.
#: A5 (enterprise program 2026-12-13): secret scanning and SBOM generation
#: are mandatory release gates now - keep this tuple in lockstep with
#: .github/workflows/ci.yml job names.
REQUIRED_JOBS = (
    "Test (Python 3.11)",
    "Test (Python 3.12)",
    "Test (Python 3.13)",
    "OS support tests (detection + package mapping)",
    "ShellCheck (installer, updater, uninstall)",
    "Python lint (ruff)",
    "Dependency audit (pip-audit)",
    "Secret scanning (gitleaks)",
    "SBOM generation (CycloneDX, full closure)",
    "Pre-commit (hygiene + ruff + bash -n)",
    "Safe-upgrade contract tests (bootstrap + updater)",
    "Install script smoke (no-service mode)",
    "Fleet simulation (100 virtual environments)",
)


def _norm(name: str) -> str:
    """Case-insensitive, whitespace-collapsed job-name normalization."""
    return " ".join(name.lower().split())


def evaluate_gate(
    runs: list[dict[str, Any]],
    jobs_by_run: dict[int, list[dict[str, Any]]],
    sha: str,
    required_jobs: tuple[str, ...] = REQUIRED_JOBS,
    workflow_name: str = REQUIRED_WORKFLOW_NAME,
    workflow_path: str = REQUIRED_WORKFLOW_PATH,
) -> tuple[bool, str]:
    """Pure gate evaluation over workflow-run + job payloads.

    ``runs``       : workflow-run dicts (id, name, path, head_sha, status,
                     conclusion) - e.g. from /actions/runs?head_sha=<sha>.
    ``jobs_by_run``: {run_id: [job dicts (name, status, conclusion)]} for
                     every run handed over.
    ``sha``        : the exact commit the release is being cut from.

    Authoritative-latest-run semantics (enterprise program 2026-12-13):

    Several runs can exist for one SHA (push + pull_request triggers, or an
    operator re-run/second invocation). The AUTHORITATIVE run is the LATEST
    one (highest run id) - exactly what a human looking at the Actions tab
    would judge. Verdict rules:

    - no run of the required workflow on the exact SHA -> reject;
    - the authoritative latest run is queued/in_progress -> reject (wait);
    - the authoritative latest run failed/was cancelled -> reject, EVEN IF
      an OLDER successful run exists on the same SHA (a stale green run
      must never authorize a release over a newer red one);
    - an OLDER failed run that a NEWER successful run supersedes (a re-run
      or second invocation) does NOT block the release;
    - on the authoritative run, EVERY required job must be present,
      completed and successful - a missing job is a rejection.

    Returns (accepted, reason). Rejections always name the blocking fact.
    """
    sha = (sha or "").lower()
    matching = [
        r
        for r in runs
        if (r.get("name") or "") == workflow_name
        and (r.get("path") or "") == workflow_path
        and str(r.get("head_sha") or "").lower() == sha
    ]
    if not matching:
        return (
            False,
            f"no '{workflow_name}' workflow run exists for commit {sha[:12]} - "
            "push the commit, wait for CI to complete, then tag",
        )
    # The authoritative run is the LATEST one on this exact SHA. Runs of
    # other workflows / other SHAs never participate in the decision.
    run = max(matching, key=lambda r: r.get("id") or 0)
    older = [r for r in matching if r is not run]
    status = run.get("status")
    conclusion = run.get("conclusion")
    if status != "completed":
        return (
            False,
            f"CI run {run.get('id')} (the LATEST run on {sha[:12]}) is "
            f"{status} (not completed) - wait for every required job to "
            "finish before tagging",
        )
    if conclusion != "success":
        return (
            False,
            f"CI run {run.get('id')} (the LATEST run on {sha[:12]}) "
            f"concluded '{conclusion}' - the authoritative latest run "
            "gates the release, not any older successful run",
        )
    jobs = jobs_by_run.get(run.get("id"), [])
    by_name = {_norm(j.get("name") or ""): j for j in jobs}
    problems: list[str] = []
    for required in required_jobs:
        job = by_name.get(_norm(required))
        if job is None:
            problems.append(f"required job '{required}' did not run")
        elif job.get("status") != "completed":
            problems.append(
                f"required job '{required}' is {job.get('status')}"
            )
        elif job.get("conclusion") != "success":
            problems.append(
                f"required job '{required}' concluded '{job.get('conclusion')}'"
            )
    if problems:
        return (
            False,
            "CI run %s (the latest on %s) does not satisfy the release "
            "gate: %s"
            % (run.get("id"), sha[:12], "; ".join(problems)),
        )
    superseded = len(older)
    return (
        True,
        "release gate passed: %d/%d required jobs successful on %s "
        "(authoritative run %s%s)"
        % (
            len(required_jobs),
            len(required_jobs),
            sha[:12],
            run.get("id"),
            f", {superseded} older run(s) superseded" if superseded else "",
        ),
    )


# ----------------------------------------------------------------------
# GitHub API plumbing (overridable for tests)
# ----------------------------------------------------------------------
def make_api_fetch(
    token: str,
) -> Callable[[str], dict[str, Any]]:
    """Build a fetch(url) -> parsed-JSON function using GH_TOKEN."""

    def fetch(url: str) -> dict[str, Any]:
        req = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "User-Agent": "uaeg-release-gate",
            },
        )
        with urllib.request.urlopen(req, timeout=30) as resp:  # nosec B310
            return json.loads(resp.read().decode("utf-8"))

    return fetch


def collect_gate_inputs(
    repo: str,
    sha: str,
    fetch: Callable[[str], dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[int, list[dict[str, Any]]]]:
    """Fetch the workflow runs for ``sha`` and the jobs of the CI ones."""
    runs_payload = fetch(
        f"https://api.github.com/repos/{repo}/actions/runs"
        f"?per_page=100&head_sha={sha}"
    )
    runs = list(runs_payload.get("workflow_runs") or [])
    jobs_by_run: dict[int, list[dict[str, Any]]] = {}
    for run in runs:
        if (run.get("name") or "") != REQUIRED_WORKFLOW_NAME:
            continue
        jobs_payload = fetch(
            f"https://api.github.com/repos/{repo}/actions/runs/{run.get('id')}/jobs?per_page=100"
        )
        jobs_by_run[run.get("id")] = list(jobs_payload.get("jobs") or [])
    return runs, jobs_by_run


def main(argv: list[str]) -> int:
    repo = argv[1] if len(argv) > 1 else os.environ.get("GITHUB_REPOSITORY", "")
    sha = argv[2] if len(argv) > 2 else os.environ.get("GITHUB_SHA", "")
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    if not repo or not sha:
        print("usage: verify_release_gate.py <repo> <sha>", file=sys.stderr)
        return 2
    if not token:
        print(
            "release gate: GH_TOKEN/GITHUB_TOKEN is not set - cannot verify "
            "the CI status of the tagged commit; refusing",
            file=sys.stderr,
        )
        return 2
    fetch = make_api_fetch(token)
    try:
        runs, jobs_by_run = collect_gate_inputs(repo, sha, fetch)
    except urllib.error.URLError as exc:
        print(f"release gate: GitHub API unreachable: {exc}", file=sys.stderr)
        return 2
    accepted, reason = evaluate_gate(runs, jobs_by_run, sha)
    print(f"release gate: {reason}")
    if not accepted:
        print(
            "release gate: REFUSED - the tagged commit is not proven by a "
            "complete, successful CI run on this exact SHA",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
