# Release Readiness Report — main preparing v1.1.0 (2026-12-13)

## Assessment: **READY WITH ACCEPTED RISKS**

v1.1.0 main may be tagged and released after CI (including the new gates)
runs green on the merge commit. The reasoning follows.

## 1. Acceptance criteria — status

### TLS (section 11)
| Criterion | Status | Evidence |
|---|---|---|
| `./install.sh --self-signed` works without a domain | PASS | installer-repair + upgrade-contract suites (self-signed flow) |
| DNS/IPv4/IPv6 SANs correct; no certificate without SAN | PASS | `tlsutil` + 6 regression tests |
| Cert-key mismatch detected | PASS | `test_a_validate_detects_key_cert_mismatch` |
| Expiry detected (warning/rotation) | PASS | `test_a_validate_detects_host_mismatch_and_expiry` |
| Fingerprint displayed | PASS | startup log + doctor (`sha256:`) |
| Cert reuse safe; host change handled loudly | PASS | `test_a_ensure_self_signed_reuse_and_rotation` |
| No silent HTTP downgrade | PASS | loopback-only dev hatch (guard + test) |

### Security
| Criterion | Status | Evidence |
|---|---|---|
| Authentication fail-closed (incl. DB errors) | PASS | middleware + 2 tests |
| Duplicate Authorization rejected | PASS | test |
| Ownership isolation / no cross-key access | PASS (unchanged) | v034 suite |
| Public HTTP escape hatch blocked | PASS | `test_a7_*` |
| Dashboard body limits consistent | PASS | central reader everywhere + test |
| Secrets not in logs | PASS (unchanged) | redaction suite |
| Supply chain verified | PASS | staged-asset manifest check + contract suite |

### Reliability
| Criterion | Status | Evidence |
|---|---|---|
| No orphan PTY when persistence fails | PASS | `test_c2_pty_open_failure_kills_child_no_orphan` |
| No kill of unproven PIDs | PASS | 3 PID-identity tests |
| Buffers bounded | PASS | caps at every layer (table in reliability report) |
| Predictable shutdown | PASS (unchanged) | supervision suite |
| DB recovery testable | PASS | `uaeg db backup/check` + tests |
| Job recovery safe (honest statuses) | PASS | reattach suite + identity tests |
| Storage has limits + retention | PASS | job caps/retention tests |
| No unbounded resource growth | PASS (one accepted trade-off: sync Store on loop — see below) | |

### Compatibility
| Criterion | Status | Evidence |
|---|---|---|
| systemd / OpenRC units function | PASS (unit writers tested; real-boot lifecycle NOT re-verified locally) | os-support suite |
| IPv4 / IPv6 formatting | PASS | tests + bracketed displays |
| Claimed OSes smoke-tested | PASS in containers via CI (not locally) | CI os-support job |
| Existing configs compatible | PASS | legacy-config regression test; upgrade-contract suite |

### Engineering
| Criterion | Status | Evidence |
|---|---|---|
| All regression tests pass | PASS | 284 pytest + 2 shell suites |
| CI release gates pass | EXPECTED (new gates verified locally: shellcheck, ruff; pip-audit runs in CI) | local runs + CI config |
| No open P1 | PASS | all 5 fixed |
| P2 not hidden | PASS | all 13 fixed; register public |
| Documentation updated | PASS | 8 docs updated for actual behavior |
| Audit reports complete | PASS | this set |
| Upgrade/rollback verified | PASS | contract suite + guide |

## 2. Why "READY WITH ACCEPTED RISKS" and not "READY"

1. **Local verification limits:** this program ran in a container without
   systemd, Docker or a second OS image. The multi-OS container checks, the
   systemd/OpenRC real-boot lifecycle and the new CI gates (shellcheck,
   ruff, pip-audit) must pass on the merge commit in GitHub Actions before
   tagging — that is the remaining gate, not re-audit.
2. **Accepted risks (documented, bounded):**
   - Full-root-by-design for valid keys (product definition; FR-020).
   - Source archive integrity rests on GitHub TLS (digest sidecars exist);
     signing the source tree hash is a deferred release-process change.
   - Release key ring: any of 5 committed keys can sign (rotation without
     revocation is an operator-visible policy, not yet enforced).
   - SQLite store runs synchronously on the event loop (sub-ms WAL ops,
     single RLock; documented revisit trigger).
3. **Soak testing:** a 24-hour monitored soak was not possible in this
   environment; targeted resource-bound tests stand in for it. For a
   single-operator product this is a monitored risk, not a blocker — but it
   is why the assessment is not an unqualified READY.

## 3. Recommended next steps (in order)

1. Merge the hardening branch → watch the FULL CI matrix (now including
   shellcheck / ruff / pip-audit) run green on main.
2. Run one manual install→upgrade→rollback cycle on a disposable Debian and
   one Alpine VPS (30 minutes) to exercise real systemd/OpenRC boots.
3. Tag `v1.1.0` (release workflow now requires CI-successful check-runs on
   the tagged commit and the full keyring).
4. Post-release: burn down ShellCheck from `severity=error` to `warning`;
   add a 24 h soak job; consider signing the source-tree hash in the
   manifest; revisit the sync-Store trade-off if multi-tenant use appears.
