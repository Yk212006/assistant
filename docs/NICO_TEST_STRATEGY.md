# NICO Test Strategy

## Principles

1. **Tests are evidence, not decoration.** A phase is not complete because a
   file exists; it is complete when a command was executed and its result
   recorded here or in the phase report.
2. **Never fake a pass.** A skipped or blocked check is reported as `skipped`
   or `blocked`. Mocks are allowed for isolated unit tests only, never as a
   substitute for end-to-end verification.
3. **Never delete a failing test or weaken an assertion** to obtain a green
   run. Baseline failures that pre-date NICO are recorded, not suppressed.
4. **Fail closed.** Security tests assert that failures deny, not allow.
5. **Every test runs isolated.** `tests/nico/conftest.py` points
   `OPENJARVIS_HOME` at a temporary directory, clears `OPENJARVIS_IDENTITY`
   and `OPENJARVIS_CONFIG`, resets the process-wide gateway before and after
   each test, and clears the `load_config` cache. No test writes to the real
   user profile.

## Levels and current coverage

| Level | Scope | NICO status |
|---|---|---|
| 1. Unit | identity, persona, config, risk classification, decision flow, memory scopes/ranking | **Covered** — 122 tests in `tests/nico/` |
| 2. Integration | config → profile → gateway → executor; CLI → gateway; memory → CLI; audit chain | **Covered** — `test_config.py`, `test_health_cli.py`, `test_gateway_bypass.py`, `test_memory.py` |
| 3. Security | denial, expiry, replay, cross-agent reuse, revocation, fail-closed, critical confirmation, credential rejection | **Covered** — 12 adversarial tests in `test_gateway_bypass.py` + 21 in `test_gateway.py` + 9 privacy tests in `test_memory.py` |
| 4. End-to-end workflows | speak/ask/research/email/calendar/GitHub/WhatsApp/shopping/Home Assistant/mobile | **Not started** — only `nico about`, `nico health`, `nico permissions` and a local-model question are executable today |
| 5. System | start the whole assistant and use it | **Partial** — CLI entry point + health checks; no voice loop, no mobile, no Home Assistant |
| 6. Recovery | restart, crash, network loss, approval persistence | **Partial** — approvals persist in SQLite and expire correctly (unit-tested); no restart/offline workstation test |
| 7. Performance | latency, RAM/CPU of local inference | **Not measured** — no benchmark run recorded |
| 8. Platform | Windows 11, iOS, Android | **Windows only** — and only the Python/CLI surface; iOS/Android absent, Rust/Tauri unbuildable here |

## Test categories (current run)

| Category | Count | Where |
|---|---|---|
| Passed | 122 | `tests/nico` |
| Failed | 0 | — |
| Skipped | 0 (within `tests/nico`) | — |
| Blocked | 0 | — |
| Not executed | hardware voice, mobile, OAuth, Home Assistant, performance, encrypted-at-rest memory | listed as external dependencies |

Existing foundation suites (regression evidence):

| Run | Failed | Passed | Skipped |
|---|---|---|---|
| Unmodified `6cb61b9` (`tests/cli tests/tools tests/security tests/core`) | 61 | 2,790 | 188 |
| With NICO changes, same suites | 61 | 2,790 | 188 |
| Unmodified `6cb61b9` (`tests/memory tests/tools`) | 41 | 1,208 | 59 |
| With NICO memory changes, same suites | 41 | 1,208 | 59 |

Identical results → **no regressions**. The 61 failures are environment-bound
(Windows ACLs/sandbox semantics, missing Rust extension, missing optional
extras, symlink privileges) and are enumerated in `NICO_BASELINE_AUDIT.md`.

## Commands

```bash
uv sync --extra dev                     # once, creates .venv
uv run pytest tests/nico -q             # NICO suite
uv run ruff check src/openjarvis/nico src/openjarvis/security/permission_gateway.py \
                 src/openjarvis/tools/_stubs.py src/openjarvis/cli tests/nico
uv run pytest tests/cli tests/tools tests/security tests/core -q   # regression
uv run nico health --no-network         # required checks must be ok
uv run nico about                       # identity smoke test
uv run nico permissions pending         # approval surface
```

## Security test checklist (Phase 2)

| Attack | Test | Expected |
|---|---|---|
| Call a high-risk tool with no approval | `test_high_risk_without_approval_is_denied_and_recorded` | denied, pending request created |
| Replay a consumed approval | `test_approval_authorizes_exactly_one_matching_call` | second call denied |
| Reuse approval with different arguments | `test_approval_does_not_cover_different_arguments` | denied |
| Reuse another agent's approval | `test_approval_does_not_cover_another_agent` | denied |
| Approve after expiry | `test_expired_approval_cannot_be_approved` | `ValueError`, execution denied |
| "Approve" by doing nothing | `test_silence_is_not_approval` | repeated calls remain denied |
| Interactive yes on a critical action | `test_interactive_approval_cannot_authorize_critical` | denied, confirmation code required |
| Critical approval without/with wrong code | `test_critical_risk_requires_confirmation_code` | refused / refused / allowed |
| Bypass via plain `ToolExecutor` | `test_executor_inherits_process_wide_gateway` | tool body never runs |
| Bypass via executor created inside `run()` | `test_lazily_created_executor_is_gated` | denied |
| Bypass via `execute_secured_tool` | `test_direct_operation_helper_is_gated` | denied |
| Gateway raises | `test_gateway_exception_denies_execution` | denied ("fail closed") |
| Audit log unavailable | `test_audit_failure_prevents_allow` | denied |
| Revoked tool/agent | `test_revocation_blocks_even_low_risk_tools`, `test_agent_revocation_blocks_all_its_tools` | denied |
| Standing allow escalates to high risk | `test_standing_allow_covers_medium_but_not_high` | high still requires approval |

## Memory test checklist (Phase 3)

| Requirement | Test |
|---|---|
| Persistence across restart | `test_memory_persists_across_restart` |
| Memory isolation between users | `test_users_do_not_see_each_others_memories`, `test_recall_never_crosses_users` |
| Duplicate prevention (scoped) | `test_duplicate_memory_is_not_stored` |
| Correction keeps kind/scope | `test_correction_updates_in_place` |
| Deletion (single / scope / all) | `test_forget_*`, `test_purge_removes_everything` |
| Credentials never stored (API, tool, extractor) | 6 secret kinds, 3 benign controls, `test_memory_manage_tool_refuses_secret_when_enforced`, `test_memory_service_drops_extracted_credentials` |
| Retrieval ranking + optional semantic score | `test_recall_ranks_the_relevant_memory_first`, `test_semantic_scorer_can_change_the_order`, `test_broken_semantic_scorer_falls_back_to_lexical` |
| Quarantined memory never recalled | `test_quarantined_memory_is_not_recalled` |
| Backup integrity + tamper refusal | `test_backup_and_restore_roundtrip`, `test_restore_rejects_a_tampered_backup` |
| Export/import roundtrip and merge semantics | `test_export_roundtrip`, `test_import_rejects_secrets_and_duplicates` |

## Known testing limitations on this host

- No Rust toolchain → PyO3 capability backend and Tauri desktop cannot be built
  or tested; the Python fallback path is what runs.
- `server` extra not installed → any FastAPI-dependent test errors at
  collection (`tests/cli/test_preset_bind.py` and others).
- `sounddevice`/`av` not installed → no microphone/speaker verification; voice
  cannot be marked tested.
- The native `openjarvis_rust` extension is missing, so the Rust-backed memory
  *document* backend fails its suites (41 failures, identical on the untouched
  tree). NICO memory uses the Python JSONL fact store, so it is unaffected;
  embedding-backed semantic recall therefore needs a caller-supplied scorer.
- No Google/GitHub/WhatsApp/Home Assistant accounts or instances → those
  workflows remain external acceptance dependencies.
