# NICO Phase 1 — Progress

Status: **COMPLETE** (see `PHASE1_IMPLEMENTATION_REPORT.md` §G).
Baseline: `PHASE1_BASELINE.md`. Branch `feature/nico-complete-remediation`,
based on `f33cbbc`. Nothing was pushed and nothing was installed as a startup
service.

| # | Task | Status | Evidence |
| --- | --- | --- | --- |
| D1 | `health` and `install status` agree, `disabled` means disabled | Done | `tests/nico/test_status.py`, live `install status`/`health` output |
| D1 | Config validation cannot crash diagnostics | Done | `read_config_facts()` returns problems; `test_status.py`, `test_doctor_nico.py` |
| D5 | Explicit risk tier for every tool | Done | 140/140 in `test_tool_inventory.py`, `jarvis doctor` |
| D5 | Capability for every tool, unknown fail closed | Done | 140/140 canonical; `system:admin` floor for unknown built-ins |
| D5 | Resolve the 39 empty `ToolSpec` capability lists | Done | Specs inherit the canonical set; 140/140 equality, 0 empty (baseline 39) |
| D5 | Minimum capability per tool, no blanket grants | Done | `channel_list`/`channel_status` → none; `record_decision`/`execute_pending_actions` no longer require `system:admin`; 2 under-declared specs completed |
| D6 | `development`/`supervised`/`restricted` profiles | Done | `test_security_profiles.py` |
| D6 | RBAC enforced by the profile | Done | `rbac_enforced()`, remote-subject tests |
| D6 | Gateway + audit mandatory for supervised/restricted | Done | hard configuration error, tested |
| — | No direct tool execution outside the gateway | Done | 2 paths migrated to `internal_dispatch`; inventory test asserts 0 |
| — | Executor outcome (including failure) audited | Done | `test_failed_execution_is_audited` |
| — | Credentials never logged in arguments | Done | `test_sensitive_arguments_never_reach_*` |
| — | HIGH needs approval, CRITICAL needs strong approval | Already held | existing `tests/nico/test_gateway.py` |
| — | Expiry, replay, argument binding, refusal | Already held | existing `tests/nico/test_gateway.py` |
| — | Audit tamper evidence and retention | Done | `audit verify|retention|prune`, `test_audit_retention.py` |
| — | `doctor` NICO diagnostics | Done | `test_doctor_nico.py`, live run |
| — | Supervised log rotation | Done | `test_log_rotation.py`, handler + wrapper |
| — | Existing NICO tests still pass | Done | 981 passed, 4 skipped |
| — | No credentials exposed in reports | Done | only paths and counts appear in these documents |

Open verification items (not defects):

1. Rotation of a real long-running supervised `serve` (handler and wrapper are
   tested; no multi-day process was run).
2. `audit prune` against real audit data (temporary databases only; the user's
   log was verified, not pruned).
3. RBAC through a live WhatsApp/mobile session (gateway-level tests only).
