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
| 1. Unit | identity, persona, config, risk classification, decision flow, memory scopes/ranking, wake word, hotkey parsing, model fit/lifecycle, desktop path/screen policy, browser URL/request/download/form policy, research citation parsing, Google query/id validation and document shaping, GitHub repository/number/query/label validation and document shaping, WhatsApp contact/account/message validation and inbound filtering, autonomy tiers, schedule validation, quiet-hours windows and notification decisions, mobile pairing digests/lockout, conversation storage, reply chunking and approval relay policy, remote bind policy, Tailscale report parsing, device-token lifecycle, backup container/passphrase policy, installer checks/shim/service commands/uninstall safety | **Covered** — 651 tests in `tests/nico/` |
| 2. Integration | config → profile → gateway → executor; CLI → gateway; memory → CLI; voice → STT/TTS/gateway; model engine → fit → gateway → persistence; agents → lifecycle; desktop tools/CLI → gateway → Windows operations; browser/web → gateway → executor → real Chromium/search; Google and GitHub tools/CLI → gateway → connectors (mocked APIs); `NicoTaskScheduler` → store → system, quiet-hours deferral → flush, crash recovery, mobile chat → SQLite history → replay, `mobile_web` HTTP API → pairing → approval relay, and `WhatsAppChatBridge` → allow-list → reply, mobile device token → HTTP API, encrypted backup → verified restore into a fresh home, and installer check → plan → apply/uninstall against a fake command runner and a temporary root | **Covered** — `test_config.py`, `test_health_cli.py`, `test_gateway_bypass.py`, `test_memory.py`, `test_voice.py`, `test_models.py`, `test_desktop.py`, `test_browser_guard.py`, `test_research.py`, `test_google.py`, `test_github.py`, `test_whatsapp.py`, `test_mobile.py`, `test_remote.py`, `test_backup.py`, `test_installer.py` |
| 3. Security | denial, expiry, replay, cross-agent reuse, revocation, fail-closed, critical confirmation, credential rejection, speech-output gating, desktop executable/sensitive-path refusal, browser SSRF/redirect/subresource blocking, download cancellation, form-field and screenshot-path guards, injection fencing, Google/GitHub write approval, WhatsApp allow-list and send gating, read/write risk tiers, autonomy-tier refusal of above-tier tools, quiet-hours notification hold, wildcard/LAN bind refusal, device-token revocation, backup ciphertext authentication, traversal and hash-mismatch refusal | **Covered** — 12 adversarial tests in `test_gateway_bypass.py` + 24 in `test_gateway.py` + 9 privacy tests in `test_memory.py` + 2 voice-output gating tests + 10 desktop policy tests + 26 browser/research tests + 4 Google + 5 GitHub and 5 WhatsApp gateway/security tests |
| 4. End-to-end workflows | speak/ask/research/email/calendar/GitHub/WhatsApp/shopping/Home Assistant/mobile | **Partial** — `nico about`, `nico health`, `nico permissions`, model status/switch/pull-gate/unload, a local-model question, a voice turn (synthesized → transcribed → model → spoken), a two-tool orchestration task, live Windows desktop info/windows/screen/open-gate runs, a real Chromium page load with DOM/download/SSRF guards, a live 3-source `nico web research` run, offline Google and GitHub tool/gateway workflows are executed, a real scheduled autonomy run completes through local Ollama, the WhatsApp bridge is compiled and driven through a real QR handshake, the paired mobile web app answers two real Ollama turns with replayed history and decides an approval, the WhatsApp chat bridge runs against a stub channel, a device token authenticates a chat turn and is then revoked, an encrypted backup restores into a fresh home, and `nico install` reports, applies and removes an installation in a temporary root (including the PowerShell bootstrap in `-DryRun`); live Google OAuth, live GitHub API calls, a linked WhatsApp account, native mobile apps and the other external-account workflows are not |
| 5. System | start the whole assistant and use it | **Partial** — CLI entry point, health checks and a hands-free voice loop; the paired mobile web app and the WhatsApp chat bridge run, but there is no native mobile app and no Home Assistant |
| 6. Recovery | restart, crash, network loss, approval persistence | **Partial** — approvals persist in SQLite and expire correctly; scheduled tasks persist, crashed `running` tasks are recovered and retried (`test_recover_*`, `test_tick_recovers_*`, plus a live run after a mid-run crash); an encrypted backup restores into a fresh home and the restored pairing still verifies; no full workstation restart, Tailscale-reconnect or network-loss drill |
| 7. Performance | latency, RAM/CPU of local inference | **Not measured** — no benchmark run recorded |
| 8. Platform | Windows 11, iOS, Android | **Windows host, browser-reachable client** — the mobile surfaces are a PWA and WhatsApp, so a phone is a client rather than a platform build; native iOS/Android apps are absent and Rust/Tauri is unbuildable here |

## Test categories (current run)

| Category | Count | Where |
|---|---|---|
| Passed | 651 | `tests/nico` (64 in `test_autonomy.py`, 99 in `test_mobile.py`, 76 in `test_remote.py` + `test_backup.py`, 43 in `test_installer.py`) |
| Failed | 0 | — |
| Skipped | 3 (`test_pairing_file_is_private`, `test_registry_file_is_private`, `test_archive_is_private`; POSIX modes on Windows) | — |
| Blocked | 0 | — |
| Not executed | human-voice wake-word session, barge-in, browser uploads/CAPTCHA/login, live GUI screenshot, native iOS/Android clients, live WhatsApp QR login and message send through Baileys, live Google OAuth/API calls, live GitHub API calls, Home Assistant, performance, encrypted-at-rest memory, a live Tailscale bind, a real logon-task registration and a clean-machine install | listed as external dependencies |

Existing foundation suites (regression evidence):

| Run | Failed | Passed | Skipped |
|---|---|---|---|
| Unmodified `6cb61b9` (`tests/cli tests/tools tests/security tests/core`) | 61 | 2,790 | 188 |
| With NICO changes, same suites (Phase 3) | 61 | 2,790 | 188 |
| With NICO changes, same suites (Phase 4) | 61 | 2,791 | 188 |
| With NICO changes, same suites (Phase 5) | 61 | 2,791 | 188 |
| With NICO changes, same suites (Phase 6) | 61 | 2,799 | 188 |
| With NICO changes, same suites (Phase 7) | 61 | 2,799 | 188 |
| With NICO changes, same suites (Phase 8) | 61 | 2,808 | 188 |
| With NICO changes, same suites (Phase 9) | 61 | 2,823 | 188 |
| With NICO changes, same suites (Phase 10) | 61 | 2,827 | 188 |
| With NICO changes, same suites (Phase 11) | 61 | 2,832 | 188 |
| With NICO changes, same suites (Phase 12) | 61 | 2,832 | 188 |
| With NICO changes, same suites (Phase 13) | 61 | 2,832 | 188 |
| With NICO changes, same suites (Phase 14) | 61 | 2,840 | 180 |
| With NICO changes, same suites (Phase 15) | 61 | 2,840 | 180 |
| Unmodified `6cb61b9` (`tests/memory tests/tools`) | 41 | 1,208 | 59 |
| With NICO memory changes, same suites | 41 | 1,208 | 59 |

Same failure count and the same 61 tests → **no regressions**. The extra passes
come from conditional tests that installed extras enable: the speech extras
earlier, and the declared `security-signing` extra in Phase 14, which turns
eight previously skipped signing tests into passes (the NICO suites are
separate and all pass). The 61 failures are environment-bound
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
uv run nico autonomy status             # tier, quiet hours, paused work
uv run nico autonomy add "morning brief" --type cron --value "0 7 * * *" --tools think
uv run nico autonomy tick               # run due tasks once (recovers crashes)
uv run nico autonomy inbox              # held notifications
uv run nico autonomy flush              # release held notifications
uv run nico autonomy start              # foreground autonomy daemon
uv sync --extra speech --extra voice   # local STT + TTS (faster-whisper, Kokoro)
uv run nico voice --devices             # real microphone/speaker list
uv run nico health                      # speech + model fit checks
uv run nico model status                # installed models + RAM/VRAM fit
uv run nico model use <model>           # gated switch, persisted
uv run nico model unload [model]        # release a loaded model
uv run nico model pull <model>          # gated download with fit preflight
uv run nico desktop info                # read-only Windows host/screen information
uv run nico desktop windows             # visible windows (read-only)
uv run nico desktop screen              # opt-in primary-screen PNG, medium approval
uv run nico desktop open <path>         # safe document/folder open, medium approval
uv sync --extra browser                 # Playwright package
uv run python -m playwright install chromium
uv run nico web search "query"          # gated web search
uv run nico web fetch https://example.com
uv run nico web research "query"        # numbered, cited report
uv run nico connect gmail               # Google OAuth (also gcalendar/gdrive/google_tasks)
uv run nico google gmail search "is:unread"
uv run nico google calendar upcoming --days 7
uv run nico google drive search "quarterly report"
uv run nico google tasks list
uv run nico connect github              # GitHub personal access token
uv run nico github repo list
uv run nico github issue list owner/repo --state open
uv run nico github pr list owner/repo
uv run nico github commit list owner/repo
uv run nico whatsapp status                # configuration; never opens the bridge
uv run nico whatsapp contacts              # allow-listed contacts
uv run nico whatsapp send +15551234567 "hello" --account assistant
uv run nico home setup --url http://homeassistant.local:8123   # verifies /api/ first
uv run nico home status --domain light
uv run nico home control light.kitchen turn_on --data '{"brightness": 120}'
uv run nico home lock lock.front_door unlock
uv run nico shop search "coffee grinder" --provider amazon
uv run nico shop show B000TEST --provider amazon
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

## Voice test checklist (Phase 4)

| Requirement | Test |
|---|---|
| Wake word required before acting on recorded speech | `test_recorded_speech_without_the_wake_word_is_ignored`, `test_recorded_speech_with_the_wake_word_is_acted_on` |
| Wake word alone triggers a prompt, not an empty command | `test_wake_word_alone_asks_for_the_request` |
| Word boundaries: "nicotine" is not the wake word | `test_unrelated_speech_is_not_addressed_to_nico` |
| Typed input never needs the wake word | `test_recorded_speech_is_untouched_without_a_matcher` |
| Push-to-talk chord parsing and detection | `test_hotkey_parses_modifiers_and_produces_control_character`, `test_push_to_talk_waits_for_the_configured_chord`, `test_push_to_talk_returns_false_on_timeout` |
| Invalid hotkeys are refused | `test_invalid_hotkeys_are_rejected`, `test_hotkey_without_ctrl_is_rejected` |
| Local-first refuses a cloud voice | `test_local_first_refuses_a_cloud_voice`, `test_cloud_voice_is_allowed_when_the_user_opts_out_of_local_only` |
| Cloud backends removed from the fallback chain | `test_local_only_restricts_the_tts_fallback_chain`, `test_plain_openjarvis_keeps_the_full_tts_fallback_chain` |
| `[nico]` voice settings drive the profile | `test_nico_voice_settings_win_when_the_profile_is_active`, `test_plain_openjarvis_keeps_its_speech_settings` |
| Spoken output is a gated action (deny and failure both mean silence) | `test_speak_does_not_synthesize_when_the_gateway_denies`, `test_speak_fails_closed_when_the_gateway_raises`, `test_authorize_voice_output_targets_the_text_to_speech_tool` |
| Device enumeration is real, not assumed | `test_audio_devices_separates_inputs_and_outputs`, `test_audio_devices_raises_a_clear_error_without_sounddevice` |
| Health reports speech truthfully | `test_speech_status_counts_real_devices`, `test_health_reports_the_speech_device_counts` |
| CLI device listing and missing-audio error | `test_voice_devices_lists_microphones_and_speakers`, `test_voice_devices_reports_a_missing_audio_stack` |

## Model lifecycle test checklist (Phase 5)

| Requirement | Test |
|---|---|
| Installed, active, loaded and fit states are reported | `test_status_reports_installed_active_and_fit`; live `model status --json` |
| A missing model is refused without substitution | `test_missing_model_is_refused_without_substitution`; live `ask -a orchestrator -m gemma4:12b` |
| RAM/VRAM guard refuses an oversized model and can be disabled | `test_memory_guard_refuses_an_oversized_model`, `test_memory_guard_can_be_disabled_explicitly` |
| Metadata is read through guardrail/telemetry decorators | `test_metadata_is_read_through_a_telemetry_wrapper` |
| `model_pull` requires high-risk approval | `test_pull_requires_gateway_approval`; live pending → denied, no download |
| Approved pull downloads then verifies installation | `test_approved_pull_downloads_and_verifies` |
| `model_switch` requires medium approval, is single use and persists both defaults | `test_switch_requires_approval_and_persists_both_defaults`; live pending → approve → success |
| Risk tiers are high/medium/low | `test_model_risk_tiers_are_ordered` |
| Local-only refuses a cloud model engine | `test_cloud_engine_is_refused_for_active_nico` |
| Orchestrator and native ReAct both run the guard | `test_agents_refuse_a_missing_model_when_nico_is_active`, `test_agents_run_when_the_local_model_is_ready` |
| CLI status emits machine-readable fit data | `test_model_status_cli_emits_json` |

## Windows desktop test checklist (Phase 6)

| Requirement | Test |
|---|---|
| System/window inspection is read-only | `test_desktop_info_is_read_only_and_reports_opt_in`, `test_window_list_parses_powershell_json`; live `desktop info` / `desktop windows` |
| Screen awareness is off by default | `test_screen_capture_is_refused_when_awareness_is_off`; live `desktop screen` refusal |
| Explicit opt-in allows the capture path | `test_screen_capture_runs_after_explicit_opt_in`; live approval + 1536×864 PNG |
| Screen/open actions use the gateway tiers | `test_windows_desktop_risk_tiers`; live pending/approve flows |
| `ask --screen` obeys the same policy | live `ask --screen` with awareness off and with a pending `nico.ask` approval |
| Executables and scripts are refused | `test_open_refuses_executables`; live approved `.exe` refusal |
| Sensitive files and paths outside the allow-list are refused | `test_open_refuses_sensitive_files`, `test_open_respects_allowed_directories` |
| Allowed document opens use the Windows association | `test_open_document_uses_shell_association` |
| Windows destructive commands and protected config paths escalate | `test_windows_system_destruction_escalates_to_critical`, `test_openjarvis_config_write_is_protected` |
| New desktop tools are classified by the data-boundary audit | `tests/security/test_data_boundary_audit.py` |

## Browser and research test checklist (Phase 7)

| Requirement | Test |
|---|---|
| Only HTTP(S) navigation, no embedded credentials | `test_non_web_schemes_are_refused`, `test_embedded_credentials_are_refused` |
| SSRF blocks private/metadata destinations | `test_private_destination_is_refused`; live loopback form/subresource refusal |
| Redirects, iframes, images and form actions are checked | `test_guard_aborts_private_requests`, `test_guard_allows_public_requests`; live loopback image abort |
| Downloads cannot silently save a file | `test_guard_cancels_downloads`; live `data:` download cancelled |
| File uploads are refused and passwords need explicit permission | `test_file_upload_field_is_refused`, `test_password_field_needs_explicit_secret_permission`; live DOM run |
| Screenshot writes obey sensitive-path and allowed-directory policy | `test_screenshot_refuses_sensitive_and_protected_paths`, `test_screenshot_risk_tier_is_medium` |
| Browser output is fenced as untrusted | `test_browser_page_requires_non_local_injection_fencing` |
| A real headless screenshot writes a PNG | live `BrowserScreenshotTool` on `example.com` (35,482 bytes) |
| Research sources are deduplicated and numbered | `test_parse_results_numbers_and_deduplicates_sources`, `test_report_has_stable_citation_numbers` |
| Empty search never invents a source list | `test_empty_report_does_not_invent_claims` |
| Search/fetch/research run through the executor/gateway | `test_research_runs_through_the_gated_tool`, `test_cli_web_research_prints_markdown`, `test_cli_web_research_json` |

## Google Workspace test checklist (Phase 8)

| Requirement | Test |
|---|---|
| Google reads are bounded and validated | `test_gmail_search_validates_and_bounds`, `test_document_to_dict_bounds_content_and_is_json_safe` |
| No connector call occurs without an authenticated account | `test_missing_google_connection_is_explicit`; live `nico google gmail search` refusal |
| Archive is medium and never runs before approval | `test_medium_archive_is_denied_before_the_tool_body_runs` |
| One approval authorizes exactly one write | `test_approved_archive_executes_once` |
| Trash is high and RSVP is medium | `test_trash_and_calendar_response_have_their_own_risk_tiers` |
| Invalid ids/queries never reach a connector | `test_gmail_search_rejects_invalid_queries`, `test_trash_tool_validation_never_reaches_connector` |
| Google output is fenced as untrusted | `test_google_tool_output_is_external_and_injection_fenced` |
| Drive query wrapping and operator pass-through are correct | `test_drive_plain_query_is_wrapped_and_escaping_is_applied`, `test_drive_operator_query_passes_through` |
| Google Docs export and binary files are refused | `test_drive_read_exports_a_google_document`, `test_drive_read_refuses_binary_types` |
| Completed tasks are excluded by default | `test_tasks_list_excludes_completed_by_default` |
| The CLI exposes all four Google groups | live `nico google --help` |

## GitHub test checklist (Phase 9)

| Requirement | Test |
|---|---|
| Repository names and issue/PR numbers are validated before REST paths | `test_repository_names_are_validated`, `test_issue_numbers_are_bounded`; connector `test_invalid_repository_is_refused_before_network` |
| No connector call occurs without an authenticated token | `test_missing_github_connection_is_explicit`; live `nico github repo list` refusal |
| Reads are bounded | `test_reads_are_bounded_and_states_are_validated`, connector body/patch truncation tests |
| A medium write is denied before the tool body runs | `test_medium_comment_is_denied_before_the_body_runs` |
| One approval authorizes exactly one merge | `test_approved_merge_executes_once` |
| All six writes require confirmation; merge is high risk | `test_write_risk_tiers_and_confirmation_flags` |
| Invalid values never reach the connector | `test_validation_never_reaches_the_connector` |
| GitHub output is fenced as untrusted | `test_github_output_is_external_and_injection_fenced` |
| Every tool has a canonical capability and a connector-network classification | `test_tools_have_canonical_capabilities`, `test_tools_are_classified_as_connector_network_surfaces` |
| The CLI exposes repo/issue/pr/commit groups | `test_github_cli_group_is_registered`; live `nico github --help` |

## WhatsApp test checklist (Phase 10)

| Requirement | Test |
|---|---|
| Contacts are normalized; an empty allow-list denies all traffic | `test_normalize_contact_accepts_phone_formats`, `test_empty_allowlist_denies_everyone` |
| Two accounts route independently with separate auth directories | `test_dual_accounts_are_routed_independently`, `test_accounts_require_unique_ids_and_auth_dirs` |
| Inbound messages outside the allow-list and group messages are dropped | `test_filter_inbound_blocks_unknown_senders_and_own_messages`, `test_filter_inbound_blocks_groups_unless_allowed` |
| Sends are denied before any channel work until approved | `test_gateway_denial_never_creates_a_channel` |
| One approval authorizes exactly one send | `test_approved_send_executes_once` |
| Unlisted contacts and oversized messages never reach the bridge | `test_send_rejects_unlisted_contact_before_creating_a_channel`, `test_send_bounds_message_text` |
| Accounts parse from `[[nico.whatsapp_accounts]]` | `test_whatsapp_accounts_are_parsed_from_toml` |
| The bridge compiles and its build matches the TypeScript source | `node node_modules/typescript/bin/tsc` (from `whatsapp_baileys_bridge/`) |
| The CLI exposes status/contacts/send | `test_whatsapp_cli_group_is_registered`; live `nico whatsapp --help` |

### Delivery protocol (`tests/channels/test_whatsapp_protocol.py`)

All of these use a fake bridge process: no Node runtime, no WhatsApp account,
no network and no real message.

| Requirement | Test |
|---|---|
| A positive acknowledgement reports the provider message id | `test_a_positive_acknowledgement_reports_the_provider_message_id` |
| A negative acknowledgement is a failure and emits no sent event | `test_a_negative_acknowledgement_is_a_failure_not_a_send` |
| A missing acknowledgement is *uncertain*, not failed | `test_a_missing_acknowledgement_is_uncertain_not_failed` |
| A delayed acknowledgement still completes | `test_a_delayed_acknowledgement_still_completes_the_send` |
| A duplicate acknowledgement is ignored | `test_a_duplicate_acknowledgement_is_ignored_safely` |
| An acknowledgement for another request never resolves this one | `test_an_acknowledgement_for_another_request_never_resolves_this_one` |
| Simultaneous sends each get their own answer | `test_simultaneous_sends_receive_their_own_acknowledgements` |
| A bridge that exits mid-wait resolves the send as uncertain | `test_a_bridge_that_exits_while_waiting_resolves_the_send_as_uncertain` |
| The caller's idempotency key reaches the bridge unchanged | `test_a_reused_client_id_is_sent_once_and_reported_once` |
| A connected status clears an error; a timeout never becomes connected | `test_a_connected_status_clears_a_reported_error`, `test_an_unanswered_status_query_keeps_the_error_and_spawns_nothing` |
| Stale generations cannot reinstate connected, QR or error | `test_a_late_connected_event_from_a_previous_generation_is_ignored`, `test_a_late_qr_event_from_a_previous_generation_is_ignored`, `test_a_late_error_from_a_previous_generation_cannot_fail_a_new_one` |
| QR payloads expire and are cleared on every transition | `test_a_qr_payload_expires_and_is_cleared`, `test_a_connected_event_clears_the_qr_payload`, `test_a_clean_shutdown_clears_the_qr_payload` |
| A JID in a provider error never reaches a log | `test_a_bridge_error_never_logs_the_recipient` |

### Bridge deduplication and stdin validation

`tests/channels/test_whatsapp_bridge_registry.cjs` and
`tests/channels/test_whatsapp_bridge_protocol_input.cjs` run the compiled
`dist/` modules under `node --test`. `tests/channels/test_whatsapp_bridge_registry.py`
wraps them for pytest and skips only when Node or the build is absent; CI builds
the bridge before running pytest, so both suites execute there.

| Requirement | Test |
|---|---|
| A retry after a `not-connected` or transient nack reaches `sendMessage` again | `A: a not-connected nack does not poison the client id`, `B: a transient send failure allows a second attempt with the same id` |
| An acknowledged id replays without a second send | `C: an acknowledged id replays its result without sending again` |
| Distinct ids stay independent | `D: different client ids keep separate acknowledgements` |
| Concurrent duplicates share one in-flight attempt | `E: concurrent requests for one id share a single send`, `E2: a failed in-flight attempt is not left poisoning the id` |
| A thrown attempt releases the id | `E3: a thrown attempt releases the id instead of leaking the entry` |
| A hung send stays uncertain and is never turned into a nack | `F: a hung send stays uncertain instead of becoming a nack` |
| The acknowledgement cache is bounded | `the acknowledged cache is bounded` |
| `null`, primitives, arrays and malformed JSON are rejected without echoing input | `a null JSON value is rejected instead of crashing the reader`, `primitive JSON values are rejected where an object is required`, `JSON arrays are rejected`, `malformed JSON is reported without echoing the input` |

### Cross-process ownership (`tests/channels/test_whatsapp_bridge_owner.py`)

| Requirement | Test |
|---|---|
| A second owner (another process or channel) is refused | `test_a_second_owner_is_refused`, `test_a_second_owner_in_the_same_process_is_refused`, `test_the_channel_refuses_to_bridge_a_directory_owned_elsewhere` |
| A lock is released on a clean shutdown | `test_the_lock_is_released_on_normal_shutdown`, `test_the_channel_publishes_state_and_releases_its_lock` |
| A dead owner is reclaimed; an unreadable lock is not a blocker | `test_a_dead_owner_is_reclaimed`, `test_an_unreadable_lock_file_does_not_block_forever` |
| A recycled pid is not mistaken for the owner | `test_a_recycled_pid_is_not_mistaken_for_the_owner`, `test_a_live_owner_with_a_matching_start_token_is_never_stolen` |
| The lock carries no credentials | `test_the_owner_record_never_contains_credentials` |
| Shared status round-trips coarse data only and fails closed | `test_a_status_file_round_trips_coarse_state_only`, `test_a_stale_status_is_not_reported_as_connected`, `test_a_corrupt_status_file_is_not_trusted`, `test_a_status_from_a_dead_owner_is_not_trusted`, `test_an_unknown_schema_version_is_refused` |

### Notification authorization and states

| Requirement | Test |
|---|---|
| A pre-authorized notification is delivered | `test_a_pre_authorized_notification_is_delivered` |
| The decision and the outcome are audited | `test_the_authorization_decision_and_outcome_are_audited` |
| A LOW ceiling requires approval and sends nothing | `test_a_low_tier_installation_requires_an_approval_and_does_not_send` |
| The approval preview hides the recipient and the message | `test_the_approval_preview_hides_the_recipient_and_the_message` |
| One approval authorizes one occurrence | `test_an_approved_notification_is_delivered_on_the_next_attempt`, `test_an_approval_for_one_message_does_not_authorize_another` |
| A denial or revocation never sends | `test_a_denied_approval_never_sends`, `test_a_revoked_tool_is_denied_without_sending` |
| Waiting for approval does not consume retry attempts | `test_an_approval_waiting_notification_is_kept_and_not_retried_as_a_failure` |
| An uncertain outcome is held, not retried automatically | `test_an_uncertain_send_is_held_and_never_retried_automatically` |
| The idempotency key survives a retry | `test_the_client_id_is_persisted_before_transmission_and_reused` |
| A legacy queue is migrated in place | `test_a_legacy_queue_is_migrated_with_the_new_delivery_columns` |

## Home and shopping test checklist (Phase 11)

| Requirement | Test |
|---|---|
| Entity ids and services are validated before any HTTP call | `test_entity_ids_are_validated`, `test_unknown_services_and_payload_fields_are_rejected`, `test_validation_never_reaches_the_connector` |
| Routine controls are medium and denied before the connector runs | `test_medium_control_is_denied_before_the_connector_runs` |
| One approval authorizes exactly one device action | `test_approved_control_executes_once` |
| Locks/alarms need the separate high-risk tool and accept no codes | `test_lock_is_high_risk_and_needs_its_own_approval`, `test_secure_control_accepts_a_lock_and_rejects_any_payload` |
| Payloads are a bounded per-domain allow-list | `test_payload_values_are_bounded`, `test_routine_control_sends_only_validated_fields` |
| Reads are filtered and bounded | `test_states_are_filtered_and_bounded` |
| Shopping is read-only and provider/query/id validated | `test_shopping_is_read_only_with_canonical_capabilities`, `test_queries_are_bounded`, `test_item_ids_are_validated` |
| Amazon signing and Flipkart parsing are real | `test_amazon_signing_is_deterministic_and_complete`, `test_flipkart_product_parsing` |
| Home Assistant and shopping output is injection-fenced | `test_home_assistant_output_is_external_and_injection_fenced`, `test_product_output_is_external_and_injection_fenced` |
| Both CLI groups exist | `test_home_cli_group_is_registered`, `test_cli_groups_are_registered`; live `--help` |

## Known testing limitations on this host

- **Module-reload interaction (pre-existing, not caused by the WhatsApp
  work).** `openjarvis.agents.tool_resolver.ensure_registries_populated()`
  reloads every `openjarvis.channels.*` and `openjarvis.tools.*` module when a
  test has cleared the registries. A reload creates new class objects, so a
  monkeypatch applied to the previous class stops applying. Consequence:
  `tests/nico/test_research.py` passes alone but two of its tests fail when
  `tests/channels` runs first, and class-identity assertions in unrelated
  suites become order-dependent. Reproduced at `b5bfb85` and still present.
  Fixing it means changing how agents resolve tools after a registry clear,
  which is outside this remediation; the new WhatsApp tests avoid
  class-identity assertions so they are unaffected.

- No Rust toolchain → PyO3 capability backend and Tauri desktop cannot be built
  or tested; the Python fallback path is what runs.
- `server` extra not installed → any FastAPI-dependent test errors at
  collection (`tests/cli/test_preset_bind.py` and others).
- Voice was verified with a real microphone capture, real Kokoro synthesis,
  faster-whisper transcription of that audio and real speaker playback. A
  human speaking a wake-word request into the microphone, barge-in during
  playback and a second device configuration were not exercised.
- The native `openjarvis_rust` extension is missing, so the Rust-backed memory
  *document* backend fails its suites (41 failures, identical on the untouched
  tree). NICO memory uses the Python JSONL fact store, so it is unaffected;
  embedding-backed semantic recall therefore needs a caller-supplied scorer.
- No Google/GitHub/WhatsApp/Home Assistant accounts or instances → those
  workflows remain external acceptance dependencies. Google OAuth, live
  mailbox/calendar/drive/tasks reads and the approved write paths were not
  executed against Google; only offline connector/API mocks and gateway flows
  were verified. The same applies to GitHub: no token or test repository was
  available, so only offline connector/API mocks and gateway flows were run.
  For WhatsApp, the bridge was compiled and driven to a real QR event, but no
  phone was available to link the account, so no message was sent or received.
  No Home Assistant instance or Amazon/Flipkart API credentials were available,
  so those connector paths were exercised only against mocked HTTP; there is
  also no cart/purchase tool because neither provider exposes a public checkout
  API.
- Windows desktop support captures the primary monitor only, does not click,
  type, focus or move windows, and does not request UAC elevation. The safe
  document-open path is unit-tested; acceptance launched no GUI document.
- Browser acceptance loaded Chromium 158 headlessly and exercised navigation,
  DOM field guards, a private form action, a blocked subresource and a cancelled
  download. It did not exercise uploads, CAPTCHA/login automation, persistent
  cookies/profiles, a user-approved download flow or a live GUI screenshot.
- `security/subprocess_sandbox.py` still uses POSIX `os.setsid`/`killpg`, so
  its Windows tests remain in the pre-existing baseline failure set; desktop
  operations do not depend on it.
