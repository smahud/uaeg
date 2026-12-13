"""Workflow contract tests (final audit 2026-12-13, A6/A5).

Locks the structural supply-chain properties of the two GitHub Actions
workflows that the release process depends on:

- both workflows parse as YAML and reference only jobs with explicit
  (least-privilege) permissions;
- EVERY third-party action is pinned to an immutable full commit SHA
  (a mutable tag ref could be retargeted by an attacker);
- the CI workflow runs on pushes to main and on pull requests;
- test containers are digest-pinned;
- the release workflow generates build-provenance attestations for the
  release artifacts (A6) with the OIDC permission required for it.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
_SHA = re.compile(r"^[0-9a-f]{40}$")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}$")


def _load(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text())


def _jobs(doc: dict) -> dict:
    # PyYAML parses the `on:` key as boolean True.
    return doc.get("jobs") or {}


def _steps(doc: dict) -> list[dict]:
    steps: list[dict] = []
    for job in _jobs(doc).values():
        steps.extend(job.get("steps") or [])
    return steps


def test_workflows_parse_and_have_jobs():
    for name in ("ci.yml", "release.yml"):
        doc = _load(name)
        assert _jobs(doc), f"{name} has no jobs"


def test_every_action_is_pinned_to_a_full_commit_sha():
    for name in ("ci.yml", "release.yml"):
        for step in _steps(_load(name)):
            uses = step.get("uses")
            if not uses:
                continue
            ref = uses.split("@", 1)[1] if "@" in uses else ""
            assert _SHA.match(ref), (
                f"{name}: action {uses!r} is not pinned to a full 40-hex "
                "commit SHA (mutable refs are a supply-chain attack vector)"
            )


def test_ci_runs_on_push_to_main_and_pull_requests():
    doc = _load("ci.yml")
    triggers = doc.get(True) or doc.get("on") or {}
    push = triggers.get("push") or {}
    assert "main" in (push.get("branches") or []), (
        "CI must run on every push to main (the release gate requires an "
        "exact-SHA successful CI run)"
    )
    # A null-valued `pull_request:` key is a valid (unfiltered) trigger.
    assert "pull_request" in triggers, (
        "CI must run on pull requests (PR governance depends on the "
        "required status checks)"
    )


def test_ci_permissions_are_least_privilege():
    doc = _load("ci.yml")
    perms = doc.get("permissions")
    assert perms == {"contents": "read"}, (
        f"CI must only request contents:read, got {perms!r}"
    )


def test_release_permissions_include_oidc_for_attestations():
    doc = _load("release.yml")
    perms = doc.get("permissions") or {}
    assert perms.get("id-token") == "write", (
        "the release workflow needs id-token:write to create artifact "
        "attestations (A6)"
    )
    assert perms.get("contents") == "write"


def test_release_generates_build_provenance_attestations():
    steps = _steps(_load("release.yml"))
    attest = [
        s for s in steps
        if "attest-build-provenance" in (s.get("uses") or "")
    ]
    assert attest, (
        "the release workflow must generate build-provenance attestations "
        "for the release artifacts (A6: a signed manifest alone is not "
        "build provenance)"
    )
    for step in attest:
        ref = step["uses"].split("@", 1)[1]
        assert _SHA.match(ref), "attestation action must be SHA-pinned"
        subject = (step.get("with") or {}).get("subject-path") or ""
        assert subject.strip(), "attestation must declare subject-path"


def test_ci_test_containers_are_digest_pinned():
    text = (WORKFLOWS / "ci.yml").read_text()
    for image in re.findall(r"(?:alpine|rockylinux|debian|ubuntu):[^\s\\]+", text):
        assert _DIGEST.search(image), (
            f"test container {image!r} must be digest-pinned (mutable tags "
            "defeat the immutable-environment guarantee)"
        )


def test_release_gate_step_uses_the_exact_sha_gate():
    text = (WORKFLOWS / "release.yml").read_text()
    assert "verify_release_gate.py" in text, (
        "the release must run the strict exact-SHA release gate"
    )
    assert '"v*"' in text, "the release workflow must only trigger on v* tags"
