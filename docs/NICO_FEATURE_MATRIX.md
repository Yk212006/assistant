# NICO Feature Matrix

Status legend: **Done** = implemented, tested and verified on this machine.
**Partial** = implemented and unit/integration tested, but a required
verification (hardware, external account, platform build) has not happened.
**Foundation only** = reusable OpenJarvis code exists but is not yet
NICO-integrated or NICO-tested. **Not started** = no NICO work exists.

Row numbers in the first table are the roadmap's delivery phases (`P00`–`P15`).
They are not the status-row numbers of `NICO_IMPLEMENTATION_PROGRESS.md`
(`S00`–`S19`); see the cross-reference there and in
`NICO_REQUIREMENTS_TRACEABILITY.md`. Evidence rows below are supporting detail,
not an additional requirement surface, and "Done" does not mean live-verified
against an account, phone or hardware.

| # | Phase | Status | Evidence / blocker |
|---|---|---|---|
| P00 | Baseline audit | **Done** | `NICO_BASELINE_AUDIT.md`; unmodified-tree run: 61 failed / 2,790 passed / 188 skipped |
| P01 | Foundation & NICO integration | **Done** | `nico` entry point, `[nico]` profile, persona, health checks, local-first enforcement; 72 NICO tests pass; regressions: 0 |
| P02 | Universal permission gateway | **Done** (local surface) | Risk tiers, approvals, TTL, single use, revocation, audit, fail-closed; 33 gateway tests incl. 12 adversarial bypass tests |
| P03 | Memory & personalisation | **Done** (local surface), semantic recall **LIVE VERIFIED** | Scoped `NicoMemory` over the existing fact store: kinds, user/project isolation, ranked recall, summaries, correction, deletion, export/import, verified backup/restore, credential rejection on every write path; 48 memory tests plus 31 for the local embedding backends |
| P04 | Voice & audio | **Done** (local surface) | `nico/voice.py` (wake word, push-to-talk, local-only profile, device reporting) + `nico/voice_session.py` (hands-free loop) + `nico voice`; real mic capture, Kokoro synthesis, faster-whisper round-trip, spoken reply through the gateway, 42 voice tests, plus a system-wide `RegisterHotKey` push-to-talk path (`--global-hotkey`, 12 tests, live-verified) |
| P05 | Local AI orchestration | **Done** (local surface) | `nico/models.py` discovery/pull/switch/unload with gateway tiers and a RAM/VRAM fit guard; `orchestrator` and `native_react` refuse missing/oversized models before inference; 13 lifecycle tests; live gated switch/pull, live unload, and a real two-tool `qwen2.5:3b` orchestration (391 → 410) |
| P06 | Windows automation | **Done** (Windows local surface) | `nico/desktop.py` + `tools/desktop.py` + `nico desktop {info,windows,screen,open}`; read-only inspection, gateway-gated screen/open actions, opt-in screen awareness, executable/sensitive-path refusals; 192 NICO tests and live capture/approval runs |
| P07 | Browser automation & research | **Done** (local surface) | Playwright/Chromium installed; `security/browser_guard.py` URL/request/download/form guards; `nico/research.py` + `nico web {search,fetch,research}` citation reports; 218 NICO tests, live Chromium navigation/DOM/download/SSRF/screenshot and live 3-source research run |
| P08 | Google productivity | **Partial** | `nico/google.py`, nine gateway tools and `nico google …` commands over the existing OAuth connectors; 30 Google tests pass; live OAuth/API run blocked by no Google consent on this host |
| P09 | GitHub integration | **Partial** | `nico/github.py`, fifteen gateway tools and `nico github …` over the existing token connector; 50 GitHub tests pass; live API run blocked by no GitHub token/test repository on this host |
| P10 | WhatsApp | **Partial** | `nico/whatsapp.py` dual-account policy, 41 tests and a compiled bridge with a live QR handshake; login/send blocked because no WhatsApp account was linked |
| P11 | Shopping & Home Assistant | **Partial (offline)** | Home Assistant connector with tiered control and read-only Amazon/Flipkart search; 53 NICO tests + 15 connector tests; live services blocked by no Home Assistant instance or shopping API keys |
| P12 | Scheduler & autonomy | **Done** (local surface) | `nico/autonomy.py` + `nico/scheduler.py` + `nico autonomy add/status/tick/inbox/flush/start`; 64 tests, live Ollama run, crash recovery, live blocked-task pause and quiet-hours hold/flush; notifications are local-only and unattended tasks pause rather than await approval |
| P13 | Mobile access (web app + WhatsApp chat) | **Done** (local surface) | `nico/mobile.py` + `nico/mobile_web.py` + `nico mobile {pair,status,web,whatsapp}`; 99 tests; live paired web app with two real `qwen2.5:3b` turns and replayed history, live approval listed/approved from the phone API, live bridge run (stranger ignored, duplicate answered once, commands). Native iOS/Android and a linked WhatsApp account remain external |
| P14 | Remote access, backup, reliability | **Done** (local surface) | `nico/remote.py` (bind policy, Tailscale detection, revocable device tokens) + `nico/backup.py` (AES-256-GCM or DPAPI, hashed manifest, verified restore); 76 tests; live refusal/allow checks, live token issue→use→revoke, live AES and DPAPI backup→restore into fresh homes. Tailscale not installed here, so no live tailnet bind |
| P15 | Deployment & installer | **Done** (local surface) | `nico/installer.py` + `nico install {status,apply,uninstall,update}` + `deploy/windows/nico-install.ps1`; 41 tests; live status, dry-run, apply/config+shim, shim execution, uninstall (state kept), purge, and a PowerShell `-DryRun`. Real logon-task registration left to the user; clean-machine install untested |

## Remediation addendum (2026-11-19)

Statuses here follow the assignment's vocabulary. "PASS" means implemented,
integrated and tested on this machine; it does not mean live-verified against
an external account or hardware.

| Area | Status | Evidence |
|---|---|---|
| Windows desktop input, windows, processes, apps, files | **LIVE VERIFIED** (input) / **PASS** (files) | `nico/desktop_control.py`, 12 tools, 18 tests; live Notepad typing + `Ctrl+A/C/S` + save, cursor move, clipboard, 276 processes, 4 windows, 142 apps |
| Provider repair, model selection, resource monitor | **LIVE VERIFIED** | `nico/provider.py`, `model_select.py`, `resources.py`; live repair with backup, healthy Ollama, real `qwen2.5:3b` reply, 19 tests |
| Multi-step task planning, dependency order, approvals, cancellation | **LIVE VERIFIED** (decomposition) / **PASS** | `nico/planner.py`, `nico plan run`; steps run through `ToolExecutor` so the gateway still applies; live `12*12`→`144.0`→`+1`→`145.0`; plan naming an unavailable tool refused before dispatch; 39 tests |
| Gmail/Calendar/Drive/Tasks writes | **ACCOUNT REQUIRED** | 13 new + 23 existing tests; no OAuth consent |
| GitHub repo/branch/commit/PR/review/delete | **ACCOUNT REQUIRED** | 7 new + 38 existing tests; no token or throwaway repo |
| WhatsApp voice notes and durable dedupe | **ACCOUNT REQUIRED** | 7 new tests; no linked phone |
| Browser downloads and uploads | **PASS** | 9 new tests, download denied by default, upload fail-closed |
| RBAC roles, inheritance, revocation, lockdown | **PASS** (policy file LIVE VERIFIED) | `nico/rbac.py`, 14 tests, gateway enforcement before approval |
| Scheduled backups, verification, rotation | **PASS** (SSD **HARDWARE REQUIRED**) | `nico/backup_schedule.py`, 11 tests |
| UPS evaluation and safe shutdown | **PASS** (battery LIVE VERIFIED, UPS **HARDWARE REQUIRED**) | `nico/power.py`; live `AC 94%` via WMI; dry-run default |
| PWA backend: auth, chat, dashboard, history | **LIVE VERIFIED** (web leg) | Real server: 401/403 checks, 11 health checks, `qwen2.5:3b` reply `PWA OK`, replayed history; 3 tests |
| HTTPS mobile transport | **PASS** (test harness LIVE VERIFIED) | `nico/tls.py`, real TLS `/healthz` round-trip |
| Hourly 08:00–00:00 briefings | **PASS** (build/schedule) / **ACCOUNT REQUIRED** (WhatsApp delivery) | `nico/briefing.py`, 10 tests, live status command |
| Server daemon reliability and crash recovery | **LIVE VERIFIED** | `nico start/status/stop` on `/health` 200; `nico watchdog` restarted a killed daemon in 20 s; detached `watchdog start/stop/status` registers its own PID; the logon task supervises instead of serving; the restart budget survives a watchdog restart; 37 tests |
| Home Assistant automation CRUD | **HARDWARE REQUIRED** | 7 new tests; shell/restart refusal; `nico home automations/automation-save/automation-delete` |
| Shopping wishlist, price history, cart plan | **ACCOUNT REQUIRED** | `nico/price_watch.py`, 9 tests; no checkout tool by design |
| Native iOS/Android apps | **NOT IMPLEMENTED** (out of scope) | Requirement is PWA + WhatsApp only |
| Marketplace order placement | **NOT IMPLEMENTED** (provider limitation) | No checkout API; cart plan stops at review |
| Telephony/SMS fallback | **NOT IMPLEMENTED** | No compliant provider selected/authorized |
| Cloud model providers | **PARTIAL** (existing, off by default) | `local_only=true`; untested here by design |

Totals for this branch: `tests/nico` **1139 passed, 4 skipped**; the nine
audited suites **5577 passed, 312 skipped, 5 deselected, 0 failed**; `ruff check`
and `ruff format --check` clean (`1577 files already formatted`).

### Completion pass addendum (2026-11-21)

Measured after the findings in `NICO_FULL_AUDIT.md`, on the tree committed
locally as `37385ad` (not pushed):

| Finding | Status | Evidence |
|---|---|---|
| Portable Apple Calendar date/time labels | **Done** | `_time_label`/`_date_label` replace `%-d`/`%-I`; `test_event_formatting_is_portable_on_every_platform` |
| WhatsApp idle-bridge heartbeat (~30 s) | **Done** | `HEARTBEAT_INTERVAL_SECONDS = 30.0`; started on connect, stopped on disconnect and process exit; 3 lifecycle tests |
| Notification authorization persisted and audited | **Done** | `notification_auth_events` + `set_notification_auth_decision(actor=, reason=, correlation_id=)`; notifier verdict threaded through every post-authorization outcome; 5 scheduler tests |
| Windows least-privilege ACLs verified, not assumed | **Done** | `security/file_utils.py` checks real SIDs (`icacls`/PowerShell) plus a broad-SID denylist; Windows ACL tests |
| Windows subprocess sandbox | **Done** | `CREATE_NEW_PROCESS_GROUP` + `taskkill /T /F`; `os.setsid` only on POSIX; portable tests |
| Windows quick scan no longer probes LUKS | **Done** | `cli/scan_cmd.py` dispatches by platform; Windows runs `check_cloud_sync_agents` |
| Installer `file://` URLs with drive letters | **Done** | `deploy/windows/install.ps1` converts with `([System.Uri]::new($repoUrl)).LocalPath` before clone |
| Every registered tool has an explicit risk tier | **Done** | measured: 140 registered tools, 0 missing from `TOOL_RISK` |
| Voice session loop covered end to end | **Done** | `tests/nico/test_voice_session.py` drives record → reply → speak with injected audio |
| Scheduled audit pruning | **Done** | `nico/maintenance.py` + scheduler tick: once a day, guarded across restarts by `audit_retention`; 13 tests |
| Prune failure, retry and interrupted-run recovery | **Done** | deterministic archive name reused after a crash, unique anchor index, 300 s retry after an error, archive written to a temp file and replaced atomically; `test_an_archive_left_by_an_interrupted_prune_is_reused`, `test_a_failed_archive_write_keeps_every_row`, `test_scheduler_retries_a_failed_prune_within_the_day` |
| Concurrent pruning safety | **Done** | one `audit_retention` anchor per prefix (unique index), chain re-verified, `test_concurrent_prunes_record_one_anchor` (5/5 stable) |
| Authorization history deduplicated across retries | **Done** | unique index ignores `created_at`; repeated verdicts keep one history row while the notification row tracks the latest timestamp |
| Rust extension memory backend | **Done (2026-11-22)** | Rust 1.89.0 + MSVC 14.44.35207 + Windows SDK 10.0.26100; `maturin develop` installed `openjarvis_rust-0.1.0-cp311-cp311-win_amd64.whl` into `.venv`; `RUST_AVAILABLE` is `True` |

### Rust backend build addendum (2026-11-22)

| Item | Status | Evidence |
|---|---|---|
| `openjarvis_rust` native extension | **Built and verified (local)** | Rust 1.89.0, MSVC 14.44.35207, Windows SDK 10.0.26100; `maturin develop` produced `openjarvis_rust-0.1.0-cp311-cp311-win_amd64.whl` and installed it editable into `.venv`; `openjarvis._rust_bridge.RUST_AVAILABLE` is `True` |
| Memory test suite | **260 passed, 9 skipped** | up from 179 passed / 71 skipped; the 9 remaining are optional third-party backends (`faiss`, `colbert-ai`, `sentence-transformers`). The same-day 236 / 14 measurement was taken before the BM25 PyO3 gap was closed |
| Nine audited suites | **5779 passed, 129 skipped, 5 deselected, 0 failed** | measured 2026-11-22 after the BM25 and Windows-permission pass; supersedes the same-day 5755 / 134 and the 5577 / 312 line above |
| Nine audited suites (shell/audit pass) | **5810 passed, 126 skipped, 5 deselected, 0 failed** | measured 2026-11-22 after the Rust `shell_exec` parity fix, the deterministic pruning tests and orphan-archive cleanup; supersedes the 5779 / 129 line above. `tests/core` 328 passed / 2 skipped; `tests/memory` 260 passed / 9 skipped |
| BM25 `delete()`/`clear()` | **Done (2026-11-22)** | exposed on the PyO3 `BM25Memory` with the core crate's exact semantics (delete → `True`/`False` for existing/absent ids; clear → count 0, recomputed term statistics); 7 Rust BM25 tests and 20 Python BM25 tests pass; the 4 `tests/memory/test_storage_suite.py` skips are removed |
| Credential file privacy on Windows | **Done (2026-11-22)** | `tests/core/test_credentials.py` asserts POSIX `0o600` on POSIX and the real DACL on Windows — one full-control ACE for the current user SID, no broad principals; a `.corrupt-*` backup is restricted through the same ACL path |
| NICO activation | **Still not installed or activated** | the extension is a local `.venv` memory backend only |
| Rust `shell_exec` execution parity | **Done (2026-11-22)** | bounded timeout with process-tree termination, allowlisted environment, validated `env_passthrough`, 100 KB per-stream truncation with explicit markers, real exit status across the PyO3 boundary (dict reply); `cargo test -p openjarvis-tools shell` 14 passed, `tests/tools/test_shell_exec.py` 40 passed / 0 skipped |
| Deterministic cross-process audit pruning | **Done (2026-11-22)** | forced winner/loser ordering via a publish-then-park handshake instead of a timed race: 6 tests over both roles, same-prefix and overlapping-prefix cases; exactly one anchor, each row archived once, loser reports "already archived by another process" |
| Orphaned archive temporary cleanup | **Done (2026-11-22)** | each archive temporary holds an OS-level lease lock released on process death; cleanup removes a temporary only after taking that lock, so a live writer, a published archive, an unleased file and a symlink are all left alone; runs at the start of every prune; 7 crash/recovery tests (1 skips: this host cannot create symlinks) |

## Verified NICO capabilities

| Capability | Test |
|---|---|
| `nico` command exists and shares all OpenJarvis subcommands | `test_health_cli.py`, manual `uv run nico --help` |
| `jarvis` compatibility alias unchanged | full baseline suites re-run: 0 regressions |
| NICO identity and persona | `test_identity.py` (12 tests) |
| `[nico]` config section parsed from the same `config.toml` | `test_config.py` (8 tests) |
| Local-only enforcement refuses cloud engines | `test_config.py`, `test_identity.py`, `test_health_cli.py` |
| Health checks distinguish ok / warn / fail / skipped | `test_health_cli.py` |
| Mobile pairing stores a digest, locks out guesses and never exposes the code | `test_mobile.py` (pairing tests) |
| Mobile chat keeps per-thread history and replays it | `test_mobile.py` (chat tests) |
| WhatsApp chat ignores strangers and duplicate message ids | `test_mobile.py` (bridge tests) |
| Mobile approvals hide the confirmation code and honour `mobile_allow_approvals` | `test_mobile.py` (approval tests) |
| Mobile web API requires the pairing code and refuses cross-origin POSTs | `test_mobile.py` (web tests) |
| Wildcard/LAN binds are refused unless requested; tailnet-only refuses other addresses | `test_remote.py` (bind policy tests) |
| Device tokens authenticate, revoke individually and never reveal digests | `test_remote.py` (registry and web tests) |
| Backups authenticate their ciphertext and restore only verified state | `test_backup.py` (create/verify/restore/hostile tests) |
| Risk classification (5 tiers + escalation) | `test_gateway.py` (8 tests) |
| Approval required for medium/high/critical | `test_gateway.py` (11 tests) |
| Critical requires confirmation code | `test_gateway.py` |
| Approval is single-use and bound to tool+agent+arguments | `test_gateway.py`, `test_gateway_bypass.py` |
| Expiry and "silence is not approval" | `test_gateway.py` |
| Revocation scopes | `test_gateway.py` |
| Every dispatch path is gated (executor, lazy executor, direct-op helper) | `test_gateway_bypass.py` (7 tests) |
| Interactive "yes" cannot approve critical actions | `test_gateway_bypass.py` |
| Gateway failure denies execution | `test_gateway.py`, `test_gateway_bypass.py` |
| Audit chain validity for gateway decisions | `test_gateway.py` |
| `nico permissions` approve/pending CLI flow | `test_health_cli.py` |
| Memories persist across a restart | `test_memory.py::test_memory_persists_across_restart` |
| Users cannot read each other's memories | `test_users_do_not_see_each_others_memories`, `test_recall_never_crosses_users` |
| Duplicate memories are not stored | `test_duplicate_memory_is_not_stored` |
| Correction updates in place, kind preserved | `test_correction_updates_in_place`, `test_correction_keeps_preference_kind` |
| Deletion by id / scope / everything | `test_forget_removes_only_the_target`, `test_forget_scope_removes_only_that_scope`, `test_purge_removes_everything` |
| Credentials are refused by the memory API, the memory tool and the extractor | 6 secret kinds + 3 benign controls + `test_memory_manage_tool_refuses_secret_when_enforced` + `test_memory_service_drops_extracted_credentials` |
| Ranked recall (lexical + recency + kind) plus local semantic scoring | `test_recall_ranks_the_relevant_memory_first`, `test_semantic_scorer_can_change_the_order`, `test_semantic_recall_finds_a_paraphrase_lexical_cannot`, live `TestLiveTransformersEmbeddings` |
| Conversation summaries | `test_conversation_summary_is_stored` |
| Export/import roundtrip with secret rejection | `test_export_roundtrip`, `test_import_rejects_secrets_and_duplicates` |
| Backup/restore with hash verification and tamper refusal | `test_backup_and_restore_roundtrip`, `test_restore_rejects_a_tampered_backup` |
| `nico memory personal/recall/export/import/backup/restore` CLI | manual run captured in the acceptance report |
| Wake word must be present before a recorded request is acted on | `test_voice.py` (5 matcher tests + 3 recording-path tests) |
| `nico.wake_word` spelling variants and multi-word wake phrases | `test_multi_word_wake_word_and_custom_variants` |
| Push-to-talk chord parsing and key detection | `test_hotkey_parses_modifiers_and_produces_control_character`, `test_push_to_talk_waits_for_the_configured_chord` |
| Push-to-talk refuses to run without an interactive terminal | `test_push_to_talk_reports_unavailable_without_a_terminal` + live run (exit 1, clear message) |
| Global push-to-talk registers the chord with Windows | `test_registers_the_chord_with_the_windows_flags`, live `test_registration_and_a_real_wm_hotkey_round_trip` |
| A chord owned by another program is reported, not downgraded | `test_a_taken_chord_is_reported_instead_of_downgraded` |
| `--global-hotkey` requires `--push-to-talk` | `test_cli_requires_push_to_talk_for_the_global_hotkey` |
| `[nico] voice/voice_backend/voice_speed` drive both `nico voice` and the `text_to_speech` tool | `test_voice.py` profile tests, `voice_preferences` delegation |
| Local-first NICO never falls back to a cloud TTS voice | `test_local_first_refuses_a_cloud_voice`, `test_local_only_restricts_the_tts_fallback_chain` |
| Spoken output passes through the permission gateway (deny = silence, gateway error = silence) | `test_speak_does_not_synthesize_when_the_gateway_denies`, `test_speak_fails_closed_when_the_gateway_raises`, live denial run with a pending `text_to_speech` approval |
| Real audio devices are enumerated, not assumed | `test_audio_devices_separates_inputs_and_outputs`, live `nico voice --devices` (16 inputs / 21 outputs) |
| Health reports speech state honestly | `test_speech_status_counts_real_devices`, live `nico health` (`ok` with device counts) |
| `llamacpp` (the registry key) counts as a local engine | `test_llamacpp_registry_key_counts_as_local` |
| Installed models are discovered with exact size/quantization, not guessed | `test_status_reports_installed_active_and_fit`; live `model status` (1.8 GB qwen2.5:3b, 7.0 GB gemma4:12b) |
| A missing model is refused, never substituted or sent to the cloud | `test_missing_model_is_refused_without_substitution`; live `ask -a orchestrator -m gemma4:12b` refusal |
| RAM/VRAM guard blocks an oversized model | `test_memory_guard_refuses_an_oversized_model`; live `fits: false` for gemma4:12b (9.6 GB needed / 9.4 GB available) |
| The guard can be explicitly disabled | `test_memory_guard_can_be_disabled_explicitly` |
| Model metadata is read through guardrail/telemetry wrappers | `test_metadata_is_read_through_a_telemetry_wrapper` |
| `model_pull` is high risk and cannot download without approval | `test_pull_requires_gateway_approval`; live pending approval then denied request, no download |
| `model_switch` is medium risk, single-use approval, persisted | `test_switch_requires_approval_and_persists_both_defaults`; live pending/approve/success |
| An approved pull verifies the model is installed | `test_approved_pull_downloads_and_verifies` |
| `model_unload` releases a loaded model | live `nico model unload gemma4:12b` (`/api/ps` empty afterwards) |
| Orchestrator and native ReAct are bound to the lifecycle | `test_agents_refuse_a_missing_model_when_nico_is_active`, `test_agents_run_when_the_local_model_is_ready` |
| Health reports model install/fit | live `nico health` → `model_lifecycle: ok` |
| Real multi-step local orchestration | live `ask -a orchestrator --tools calculator` → `calculator 391.0`, `calculator 410.0`, final 410, `turns: 2` |
| Windows system and window inspection is read-only | `test_desktop_info_is_read_only_and_reports_opt_in`, live `nico desktop info` and `nico desktop windows` (4 visible windows) |
| Screen awareness is off by default and refuses before capture | `test_screen_capture_is_refused_when_awareness_is_off`, live `nico desktop screen` and `nico ask --screen` refusals |
| Screen capture is a gateway-gated medium action | `test_windows_desktop_risk_tiers`, live pending `desktop_screen` → approval → 1536×864 PNG |
| `ask --screen` uses the same screen policy and gateway | live `nico ask --screen` created a separate `nico.ask` pending request instead of capturing |
| Desktop open refuses executables, sensitive files and paths outside `security.allowed_dirs` | `test_open_refuses_executables`, `test_open_refuses_sensitive_files`, `test_open_respects_allowed_directories`; live approved `.exe` refusal |
| Desktop open uses the Windows shell association for allowed documents | `test_open_document_uses_shell_association` |
| Windows destructive commands escalate to critical | `test_windows_system_destruction_escalates_to_critical`, `test_openjarvis_config_write_is_protected` |
| Desktop tools are classified in the data-boundary audit | `tests/security/test_data_boundary_audit.py` (201 passed, 4 skipped) |
| Browser navigation refuses non-web schemes, embedded credentials and private destinations | `test_non_web_schemes_are_refused`, `test_embedded_credentials_are_refused`, `test_private_destination_is_refused`; live `example.com` loaded, loopback form action refused |
| Every browser subresource and redirect target is checked, without caching allows | `test_guard_aborts_private_requests`, `test_guard_allows_public_requests`; live loopback image aborted |
| Browser downloads are blocked and recorded | `test_guard_cancels_downloads`; live `data:` download cancelled |
| File-upload and password fields are constrained | `test_file_upload_field_is_refused`, `test_password_field_needs_explicit_secret_permission`; live DOM run |
| Screenshot destinations obey file policy and write risk | `test_screenshot_refuses_sensitive_and_protected_paths`, `test_screenshot_risk_tier_is_medium` |
| Hostile browser output is fenced before it reaches a model | `test_browser_page_requires_non_local_injection_fencing` (real injection scanner, `injection_flagged=high`) |
| Research reports use stable numeric citations and deduplicated sources | `test_parse_results_numbers_and_deduplicates_sources`, `test_report_has_stable_citation_numbers`; live 3-source `nico web research` run |
| Research never invents a bibliography when search is empty | `test_empty_report_does_not_invent_claims` |
| Search/fetch/research run through the gateway and tool executor | `test_research_runs_through_the_gated_tool`, `test_cli_web_research_prints_markdown` |
| Google reads are read-only and bounded | `test_gmail_search_validates_and_bounds`, `test_document_to_dict_bounds_content_and_is_json_safe`, connector `list_events`/`search_files` tests |
| Gmail archive is medium and denied before the tool body without approval | `test_medium_archive_is_denied_before_the_tool_body_runs` |
| An approved Gmail archive runs once and a replay is denied | `test_approved_archive_executes_once` |
| Gmail trash is high and Calendar RSVP is medium | `test_trash_and_calendar_response_have_their_own_risk_tiers` |
| Google writes cannot run without explicit confirmation outside NICO | `requires_confirmation=True` on archive/trash/respond; tests exercise direct denial |
| Google output is treated as untrusted and injection-fenced | `test_google_tool_output_is_external_and_injection_fenced` |
| Missing Google credentials fail with the exact connect command | `test_missing_google_connection_is_explicit`, live `nico google gmail search` refusal |
| Drive binary files are refused; Google Docs export as text | `test_drive_read_exports_a_google_document`, `test_drive_read_refuses_binary_types` |
| Completed Tasks are excluded by default | `test_tasks_list_excludes_completed_by_default` |
| `nico google …` is registered on the shared CLI | live `nico google --help` (gmail/calendar/drive/tasks groups) |
| GitHub reads are read-only and repository/number inputs are validated | `test_reads_are_bounded_and_states_are_validated`, `test_repository_names_are_validated`, `test_issue_numbers_are_bounded`; connector tests refuse bad paths |
| GitHub comments, labels and issue state changes are medium and denied before the tool body | `test_medium_comment_is_denied_before_the_body_runs`, `test_write_risk_tiers_and_confirmation_flags` |
| An approved merge runs once and a replay is denied | `test_approved_merge_executes_once` |
| GitHub writes cannot run without explicit confirmation outside NICO | `requires_confirmation=True` on all six writes; `test_write_risk_tiers_and_confirmation_flags` |
| GitHub output is treated as untrusted and injection-fenced | `test_github_output_is_external_and_injection_fenced` |
| Missing GitHub credentials fail with the exact connect command | `test_missing_github_connection_is_explicit`; live `nico github repo list` refusal |
| Every GitHub tool is a connector-network surface with a canonical capability floor | `test_tools_are_classified_as_connector_network_surfaces`, `test_tools_have_canonical_capabilities` |
| `nico github …` is registered on the shared CLI | `test_github_cli_group_is_registered`; live `nico github --help` |
| WhatsApp contacts are normalized and an empty allow-list denies everyone | `test_normalize_contact_accepts_phone_formats`, `test_empty_allowlist_denies_everyone` |
| Two WhatsApp accounts route independently and never share auth directories | `test_dual_accounts_are_routed_independently`, `test_accounts_require_unique_ids_and_auth_dirs` |
| Group messages are denied by default | `test_filter_inbound_blocks_groups_unless_allowed` |
| WhatsApp sends are high risk and denied before the channel opens | `test_gateway_denial_never_creates_a_channel` |
| One approval authorizes exactly one WhatsApp send | `test_approved_send_executes_once` |
| Unlisted contacts are refused before any bridge work | `test_send_rejects_unlisted_contact_before_creating_a_channel` |
| WhatsApp send/status have canonical capabilities and boundary classes | `test_tools_have_canonical_capabilities_and_boundary_classes` |
| `[[nico.whatsapp_accounts]]` parses from the same config.toml | `test_whatsapp_accounts_are_parsed_from_toml` |
| The Baileys bridge builds and emits a real QR event | `npm run build`, live `{"type":"qr"}` and Python channel QR receipt |
| `nico whatsapp …` is registered on the shared CLI | `test_whatsapp_cli_group_is_registered`; live `nico whatsapp --help` |
| Home Assistant entity ids and service names cannot inject API paths or arbitrary services | `test_entity_ids_are_validated`, `test_unknown_services_and_payload_fields_are_rejected` |
| Routine controls are medium risk and denied before the connector runs | `test_medium_control_is_denied_before_the_connector_runs` |
| One approval authorizes exactly one device action | `test_approved_control_executes_once` |
| Locks and alarms are a separate high-risk tool with no payload (no codes) | `test_control_refuses_locks_and_secure_refuses_routine_devices`, `test_secure_control_accepts_a_lock_and_rejects_any_payload`, `test_lock_is_high_risk_and_needs_its_own_approval` |
| Service payloads are a bounded allow-list per domain | `test_payload_values_are_bounded`, `test_routine_control_sends_only_validated_fields` |
| Home Assistant reads are filtered and bounded | `test_states_are_filtered_and_bounded` |
| Shopping search/product are read-only and provider-validated | `test_default_provider_and_bounds`, `test_explicit_provider_must_be_configured`, `test_shopping_is_read_only_with_canonical_capabilities` |
| Shopping queries and item ids are bounded | `test_queries_are_bounded`, `test_item_ids_are_validated` |
| Amazon requests are SigV4-signed and Flipkart responses parse | `test_amazon_signing_is_deterministic_and_complete`, `test_flipkart_product_parsing` |
| No cart or purchase operation exists; checkout is manual | tool set is exactly `shopping_search` + `shopping_product`; `test_shopping_is_read_only_with_canonical_capabilities` |
| Both CLI groups are registered | `test_home_cli_group_is_registered`, `test_cli_groups_are_registered`; live `nico home --help`, `nico shop --help` |
| Scheduled tasks are bound to the autonomy tier | `test_low_tier_allows_read_only_and_low_tools`, `test_medium_tool_is_blocked_at_low_tier`, `test_create_task_refuses_tools_above_the_tier`; live `nico autonomy tick` refusing `home_assistant_lock` |
| Blocked work pauses without executing or retrying forever | `test_blocked_task_is_paused_and_never_reaches_the_system` |
| Quiet hours hold notifications and `flush` releases them | `test_notification_is_held_overnight_then_delivered`, `test_notification_decision_holds_during_quiet_hours`; live hold/flush run |
| Interrupted runs are recovered on restart and on the next tick | `test_recover_returns_interrupted_tasks_to_the_queue`, `test_tick_recovers_a_crashed_run_before_polling`; live recovery after a mid-run crash |
| A scheduled run really executes locally and its output is logged | live `nico autonomy add` → `tick` with `qwen2.5:3b` ("autonomy ready"), run log and notification recorded |
| Schedule input is validated before it is stored | `test_create_task_validates_the_schedule`, `test_create_task_requires_a_prompt`, `test_create_task_bounds_the_tool_list` |
| `nico autonomy …` is registered on the shared CLI | `test_cli_add_schedules_an_allowed_task`, `test_cli_status_reports_the_tier`, `test_cli_inbox_lists_held_notifications_and_flush_delivers`; live `nico autonomy --help` |

## Not claimed

No phase beyond 12 is NICO-complete. Nothing in the matrix above is marked
"Done" on the strength of a file existing: every Done row has an executed test
or an executed command behind it. External-account and mobile rows remain
external acceptance dependencies. Voice is marked Done for the local surface
only: a wake-word conversation driven by a real human voice, barge-in during
playback, and a second audio device configuration were not exercised. Windows
desktop support is marked Done for the local inspection/capture/open surface
only: it captures the primary monitor, does not click or type into windows, does
not focus or move windows, and the safe-document open is unit-tested rather
than launched in a GUI during acceptance. Browser support is marked Done for
the local policy/research surface only: downloads are always blocked rather
than a user-approved save flow, uploads and CAPTCHA/login automation are not
implemented, cookies/profiles are not persisted, and the live acceptance run
exercised navigation, DOM guards, subresource blocking, downloads and research
but not a GUI screenshot. Google is marked Partial: policy, CLI, connector
operations, gateway denials/approvals and injection fencing are tested offline,
but no live OAuth consent or Google API request was possible without a user
account and client credentials. GitHub is marked Partial for the same reason:
validation, bounded reads, gateway denials/approvals, risk tiers and injection
fencing are tested offline, but no GitHub token or test repository was
available, so no live repository, issue or pull-request request was executed.
WhatsApp is Partial for the same reason: policy, allow-lists, dual-account
routing, gateway approval and the compiled bridge's QR handshake are verified,
but no account was linked, so no message was sent or received. Mobile access is marked Done for the local surface only: the paired web app and
the WhatsApp chat bridge run, but there is no native iOS/Android client, no
phone was linked to the Baileys bridge (its chat path was exercised with a stub
channel), LAN access is plain HTTP until Tailscale lands in Phase 14, and a
model turn whose tool needs approval reports the approval instead of blocking.
Shopping and
Home Assistant are offline-verified for the same reason: no HA instance or
shopping API credentials were available, and no purchase/cart action exists by
design because neither service exposes a public checkout API. Scheduler and
autonomy are marked Done for the local surface only: tasks persist, obey the
risk tier, hold overnight notifications and recover from a crash, but no push
channel delivers those notifications beyond the local log/inbox, no multi-day
daemon soak was run, and a task above the tier pauses instead of collecting an
approval for later.

## Fourth pass — independent review, POSIX status, archive inspection (2026-11-22)

| Claim | Evidence |
|---|---|
| Retention never deletes a row it did not archive | prefix-only selection plus `DELETE ... WHERE id <= ? AND timestamp < ?`; `test_the_deleted_rows_are_exactly_the_archived_rows`, `test_a_backdated_row_above_a_recent_one_survives`, `test_a_newer_row_does_not_block_the_prefix_below_it` |
| A drained audit log keeps recording a verifiable chain | ids continue above the last anchor and `tail_hash()` falls back to the anchor hash; `test_new_records_after_a_full_prune_stay_verifiable` (tampering the new row must fail verification), `test_a_second_prune_cycle_records_its_own_anchor` |
| A delete is authorised only by an archive that holds every row of the prefix | `_archive_covers_prefix` compares the full `(id, row_hash)` sequence; `test_prune_refuses_to_delete_against_an_incomplete_archive` |
| A temporary that disappears mid-cleanup is not a failure | `FileNotFoundError` is not reported in `failed` and logs no warning; `test_a_temporary_that_vanishes_is_not_reported_as_a_failure` |
| Retained archives can be inspected without changing anything | `nico audit archives list` / `show` / `verify`; 30 tests in `tests/security/test_audit_archives.py`, including a file-digest snapshot before and after every command |
| Archive contents need a separate permission from archive metadata | `Capability.AUDIT_READ` (`audit:read`) via the existing `CapabilityPolicy`; `test_record_inspection_is_denied_by_the_capability_policy`, `test_record_inspection_is_denied_by_deny_by_default` |
| POSIX shell termination | **not verified** — no WSL, no container, no POSIX host, and a Linux cross-check stops at `rusqlite`'s C build script; see `NICO_RUST_BACKEND.md` |

## Fifth pass — retention diagnostics and health integration (2026-11-22)

| Claim | Evidence |
|---|---|
| The owner can see that retention is holding records back, and why | `nico audit status`, `nico audit held-back`, and the shared `diagnose()` in `security/audit_retention.py`; 8 distinct states; `test_one_backdated_row_above_a_recent_row_is_held_back`, `test_multiple_held_back_rows_collapse_into_ranges`, `test_status_command_reports_held_back_rows` |
| A held-back record is never reported as an integrity failure | `retention_view()` checks the chain and archives first, then warns for held-back rows; `test_view_warns_on_held_back_rows_and_flags_worsening`, `test_status_exits_nonzero_only_on_an_integrity_failure`, `test_health_warns_on_one_held_back_row` |
| A missing or tampered archive is an error, never a warning | `test_a_missing_archive_is_an_error_not_a_warning`, `test_a_tampered_archive_is_an_error`, `test_health_fails_on_a_broken_archive_chain`, `test_doctor_fails_on_a_missing_archive` |
| Health and doctor read the same diagnostic and cannot disagree | `_check_audit_retention` and `_check_nico_audit` both call `retention_view()`; `test_complete_retention_lifecycle` asserts the same verdict from both |
| Health checks never prune, delete, repair, re-anchor or probe a lease | `mode=ro`, `probe_leases=False`, `archives_limit=1`; `test_health_changes_nothing_on_disk` (file digests), `test_health_leaves_the_anchor_alone`, `test_diagnose_writes_nothing`, `test_a_temporary_archive_is_reported_and_never_deleted` |
| Diagnostics are aggregate; record contents still need `audit:read` | `diagnostic.to_dict()` carries no preview text (`test_the_diagnostic_carries_no_payloads`); `held-back --records` is denied by the capability policy (`test_held_back_records_require_audit_read`) |
| The chain formula lives in one place | `row_chain_hash()` is used by `log()`, `verify_chain()`, `audit_archives._verify_rows()` and the diagnostic |
| Doctor no longer opens the audit log read-write | `_check_nico_audit` used to construct `AuditLogger` (creating tables, collapsing duplicate anchors); `test_doctor_does_not_write_to_the_log` snapshots every file |

## Sixth pass — POSIX process-tree termination (2026-11-22)

The fifth-pass row that marks POSIX shell termination **not verified** described
the state before this pass and is kept as written. Its current status:
implemented, compiled and linted for Linux, **execution still pending CI**.

| Claim | Evidence |
|---|---|
| Process-tree termination does not depend on `PATH` | `terminate_tree` calls `kill(2)` through `libc`; `a_shadowed_kill_on_path_does_not_weaken_termination` puts a fake `kill` first on `PATH`, asserts it is never executed and the descendant still dies |
| A timed-out command's descendants die with it | `process_group(0)` at spawn; `kill(-pgid, SIGTERM)` then `SIGKILL`; `a_timed_out_tree_terminates_a_sleeping_descendant`, `repeated_timeouts_leave_no_orphans` |
| Graceful termination comes before forced termination | 500 ms `TERM_GRACE`; `a_timed_out_tree_receives_sigterm_before_sigkill` (the descendant writes a marker from its own trap), `a_descendant_that_ignores_sigterm_is_force_killed` |
| The shell leads a dedicated process group | `CommandExt::process_group(0)`; `a_spawned_shell_leads_its_own_process_group` asserts `getpgid(child) == child` |
| The tool never signals its own group or an unrelated process | `is_signalable_group` refuses 0, 1, own group and own pid; `this_process_and_its_group_are_never_signal_targets`, `an_unrelated_process_is_not_signalled` |
| No zombie and no unbounded wait on the timeout path | bounded `reap`; `a_spawned_shell_leads_its_own_process_group` asserts the direct child was reaped |
| Concurrent executions keep independent process trees | per-run group; `concurrent_runs_terminate_only_their_own_groups` (four threads, four distinct descendant pids) |
| Windows process-tree termination is unchanged | `taskkill /F /T /PID` retained; 15 Rust shell tests and 41 Python `shell_exec` tests pass on Windows |
| POSIX tests actually run | **pending** — 13 POSIX tests exist and compile for `x86_64-unknown-linux-gnu`, but none has been executed; CI job `posix-shell` in `.github/workflows/ci.yml` is the first runtime |
## Multi-device readiness audit (2026-11-22)

Added by the audit pass described in `docs/NICO_ARCHITECTURE.md` §22. Verdicts
describe the code at `a881c56`; "Implemented" means the code path exists and is
reachable, not that a phone was ever used against it. No device, tailnet or
second machine was involved.

| Capability | Verdict | Evidence |
|---|---|---|
| One central state store | **Implemented** | `memory/store.py`, `scheduler/store.py`, `security/permission_gateway.py`, `security/audit.py` — all SQLite on the host; neither frontend keeps its own database |
| Installable client (PWA) | **Implemented** | `vite-plugin-pwa` manifest, standalone display, 192/512 icons, workbox denylist for `/v1/`, `/api/`, `/health`, `/dashboard`; served from `server/static` |
| Installable phone client | **Implemented** | `nico/mobile_web.py` `/m/` app with its own manifest, service worker, icon and CSP |
| Same-origin API by default | **Implemented** | `lib/api.ts` `getBase()` returns `''` unless a saved URL or `VITE_API_URL` says otherwise |
| API authentication | **Implemented (single key)** | `AuthMiddleware` on `/v1/*`, `/api/*`, `/metrics`, `/docs`, `/openapi.json`, `/redoc` |
| Non-loopback bind requires a key | **Implemented** | `check_bind_safety` exits when the host is not loopback and no key is configured |
| WebSocket authentication | **Implemented** | Header Bearer or `openjarvis.key.b64url.` subprotocol, checked before `accept()` |
| Bind policy / Tailscale detection | **Implemented** | `evaluate_bind`, `tailscale_report`, `find_tailscale_ipv4`, `remote_tailscale_only`, `--tailscale` |
| Multi-device shared conversations | **Implemented** | `server/multidevice.py` (`ConversationStore`), `/v1/conversations[/{id}/messages]` with `since` catch-up and idempotent create/append |
| Multi-device background tasks | **Implemented** | `TaskRegistry`, `TaskRunner` (server-side run-once, owner/status/result), `/v1/tasks` |
| Device-token API access | **Implemented** | `AuthMiddleware(device_verifier=...)`, `DeviceRegistry.verify`, `request.state.device_id`, per-device revocation |
| Client outbox / local fallback | **Implemented (in-process tests)** | `nico/client_sync.py` `Outbox`, `CentralClient` (`central` vs `local-fallback`), ordered replay |
| Agent-event replay | **Implemented** | `ws_bridge` event sequence + bounded history, `/v1/agents/events?since=<seq>` |
| Chat requests use the shared conversation store | **Implemented** | `/v1/chat/completions` accepts `conversation_id` / `conversation_key` / `client_message_id`; the user and assistant turns are stored once and a retry returns the recorded reply |
| One generation per request id | **Implemented (one claim, not exactly-once)** | `ConversationStore.reserve_reply` / `complete_reply` / `release_reply` over the `chat_calls` table; a crash between generating and recording is recovered after `REPLY_STALE_SECONDS` and may repeat that work |
| Desktop client uses the central conversation | **Implemented (in-process + typecheck)** | `frontend/src/lib/chat-sync.ts` (durable outbox, `central` vs `local-fallback`), `InputArea` sends the conversation fields, `SyncBadge` says which mode it is in |
| Persistent state under NICO's data directory | **Implemented** | `_resolve_shared_db_path`, `MultiDeviceState.for_config` resolves a relative `multi_device_db_file`, `client_sync.default_outbox_path` |
| Revoked device stops receiving live events | **Implemented** | `/v1/agents/events` accepts a device token and re-checks it (read-only `inspect`) before every send, then closes the socket |
| Replay says when it cannot cover the client | **Implemented** | `replay_gap` marker when `since` predates the retained window |
| Queued replay is never reordered | **Implemented** | `CentralClient.sync` stops at a stalled message; the desktop outbox stops at the first failure |
| A task accepted before a restart runs | **Implemented** | `TaskRunner.resume_pending()` (pending only), called by `jarvis serve` |
| Per-device token store | **Implemented** | `DeviceRegistry`: digest-only, `last_seen`, per-device `revoke` |
| Enrollment issues a device token | **Missing** | `/v1/mobile/pair` returns the same pairing code, not a token |
| Individual revocation in normal use | **Missing** | Only CLI-issued tokens can be revoked individually; a paired phone shares the code, so rotation affects every device |
| Credential expiry / renewal | **Missing** | No `expires_at` on API key, pairing code or device token |
| Device identity in approvals | **Partial** | Approvals are shared and consistent; `decided_by` is a surface label (`mobile-web`, `whatsapp`), not a device id |
| Device identity in audit | **Missing** | `SecurityEvent` has no actor/device field |
| Device-scoped roles | **Missing** | `rbac_enforce` defaults off; no surface sets `current_subject`, so the subject resolves to the agent id or the local owner |
| TLS on the backend | **Missing** | `nico/tls.py` is wired into the mobile server only; FastAPI serves plain HTTP |
| TLS on the phone app | **Implemented (opt-in)** | `resolve_config_tls` + socket wrap after `bind()`; TLS 1.2 floor |
| CORS not used as auth | **Implemented** | Bearer/subprotocol auth; literal `"*"` stripped from origins |
| Admin/docs endpoints gated | **Implemented** | `/docs`, `/redoc`, `/openapi.json`, `/metrics` require the key when one is set |
| Duplicate notification suppression | **Implemented** | `dedupe_key` per task+occurrence, `client_id` persisted before send, atomic claim |
| Duplicate chat suppression | **Missing** | No request id on `/v1/mobile/chat` or `/v1/chat` |
| Reattach to an in-flight turn | **Missing** | No turn id; a dropped WebSocket loses the answer |
| Crashed task recovery | **Implemented** | `NicoScheduler.recover()` returns `running` rows to `active` before the loop starts |
| Client retry / reconnect | **Missing** | `apiFetch` is a single fetch; no backoff in the shared client |
| Backup completeness | **Implemented** | Config, approvals, mobile DB, pairing, device registry, scheduler, memory, sessions, traces; AEAD/DPAPI container, verified restore |
| Offline notification to a phone | **Partial** | Persisted + deferred + retried through WhatsApp; no Web Push |

### Not claimed by this pass

- No phone, tablet or second laptop was connected. The capability rows are code
  evidence, not a multi-device live run.
- No tailnet was joined; `tailscale_report` was inspected, not executed against a
  real daemon.
- No TLS handshake was performed against a real device certificate in this pass
  (the existing `tests/nico/test_tls.py` round-trip is prior evidence).
- The gap between the PHASE1 report's claim ("mobile and WhatsApp set
  `current_subject`") and the code (zero `current_subject.set` calls) is recorded
  in §22.6 of the architecture document; the historical report was left as
  written.

## P0-1 implementation evidence (2026-11-22)

Rows that this change moves. Everything not listed here keeps its 2026-11-22
audit verdict; §23 of `docs/NICO_ARCHITECTURE.md` describes the mechanism.

| Capability | Status | Evidence |
|---|---|---|
| Per-device token issued at enrollment | **implemented** | `_enroll` in `nico/mobile_web.py`; `TestDeviceEnrollment::test_pairing_issues_a_device_token` |
| Pairing code is not an API credential | **implemented** | `_check_auth` verifies the device registry only; `test_pairing_code_is_not_a_credential` |
| Distinct credential per phone | **implemented** | `test_two_devices_get_different_tokens`, `test_both_devices_are_registered_independently` |
| Token authenticates only its own device | **implemented** | `test_each_token_authenticates_only_its_own_device`, `test_a_device_cannot_claim_another_identity` |
| Revoking one device leaves others working | **implemented** | `test_revoking_one_device_leaves_the_other_working` |
| Plaintext tokens never stored server-side | **implemented (already true)** | digest-only table; `test_storage_holds_only_token_digests` |
| Token never in lists, logs, URLs or errors | **implemented** | `test_device_list_never_shows_tokens`, `test_failed_pairing_does_not_leak_secrets`, `test_unknown_token_response_does_not_echo_it` |
| Client stores a token, not the code | **implemented** | `localStorage['nico.device-token']`; `test_client_stores_a_token_not_the_pairing_code` |
| Client reconnects after a server restart | **implemented** | `test_token_survives_a_backend_restart` |
| Owner API key unchanged and separate | **implemented (untouched)** | device token rejected where the owner key is required; `test_owner_api_key_is_not_a_mobile_credential` |
| Credential expiry / renewal | **implemented in P0-2** — see the table below | P0-2; §24 of the architecture document |
| Device identity in audit events | **implemented in P0-3** — see the table below | P0-3; `SecurityEvent` carries `actor_type`/`actor_id`/`device_id`/`surface` in the hashed chain |
| Device token on the FastAPI/WebSocket surface | **not implemented, by design** | `/m/` polls HTTP; `/v1/ws` remains owner-key only |
| Device list/revoke in the app UI | **not implemented** | P1; CLI only (`nico remote devices list/revoke`) |
| Native/OS-backed token storage | **not implemented** | `localStorage`; XSS caveat in §23.5 |

## P0-2 implementation evidence (2026-11-22)

Rows that this change moves. Everything not listed keeps its earlier verdict;
§24 of `docs/NICO_ARCHITECTURE.md` describes the mechanism.

| Capability | Status | Evidence |
|---|---|---|
| Device token expires | **implemented** (30 days, `nico.device_token_ttl_days`) | `DeviceRegistry.issue`/`inspect`; `test_issued_token_records_a_deadline`, `test_exactly_at_expiry_is_rejected`, `test_just_after_expiry_is_rejected` |
| Expired is distinguishable from revoked | **implemented** (internally; `401 expired-device` vs `401 bad-device`) | `test_expired_and_revoked_are_distinguishable`, `test_expired_token_gets_a_distinct_error` |
| Pairing code expires | **implemented** (60 minutes, `nico.mobile_pairing_ttl_minutes`) | `test_a_code_expires_at_the_boundary`, `test_expired_pairing_code_cannot_enroll`, `test_a_file_without_an_expiry_must_be_rotated` |
| Pairing lockout unaffected by expiry | **implemented** | `test_the_lockout_survives_expiry` |
| Explicit device-token renewal | **implemented** (`POST /v1/mobile/renew`) | `test_renewal_rotates_the_secret_and_keeps_the_identity`, `test_renewal_rotates_over_http` |
| Old token dies at renewal | **implemented** | `test_old_token_stops_working_after_renewal`, `test_renewal_keeps_the_device_working_and_kills_the_old_token` (browser) |
| A device can renew only itself | **implemented** | `test_a_device_cannot_renew_another_device`, `test_renew_ignores_a_supplied_device_id` |
| Failed renewal keeps the working token | **implemented** | `test_a_failed_renewal_keeps_the_working_credential` |
| Pairing code cannot renew | **implemented** | `test_renew_rejects_the_pairing_code` |
| In-place schema migration | **implemented**, fail closed for legacy rows | `TestDeviceSchemaMigration` (3 tests) |
| Expiry survives a restart | **implemented** | `test_expiry_survives_a_restart`, `test_two_devices_keep_independent_deadlines` |
| Deterministic expiry tests | **implemented** (injected clock, no sleeps) | `_Clock` in `tests/nico/test_remote.py` |
| Client handles expiry and renewal | **implemented**, browser-verified | `test_client_shows_the_expired_and_renewal_paths`; Playwright run in `docs/NICO_TEST_REPORT.md` |
| Server reports expiry to the client | **implemented** (`expires_at`, `device_expires_at`) | `test_status_reports_the_expiry`, `test_dashboard_includes_the_device_identity` |
| Short-lived access + refresh tokens | **not implemented** | separate roadmap row; renewal is explicit, not a refresh loop |
| Audit row for renewal or expiry | **implemented in P0-3** for renewal, enrollment and revocation | `device_renewed`/`device_enrolled`/`device_revoked`; an expiry *refusal* is still not a distinct event |
| Immediate revocation/expiry push to a device | **not implemented** | a device learns on its next request |

## P0-3 implementation evidence (2026-11-22)

Rows this change moves. §25 of `docs/NICO_ARCHITECTURE.md` describes the actor
model, the versioned chain hash and the surface wiring.

| Capability | Status | Evidence |
|---|---|---|
| Authenticated actor per request | **implemented** (`security/actor.py`) | `test_use_actor_publishes_the_actor_for_the_block`, `test_two_devices_hold_different_actors` |
| Mobile identity from the verified token | **implemented** | `test_dashboard_identity_comes_from_the_token`, `test_a_mobile_device_is_never_the_local_owner` |
| Client-supplied device id cannot spoof | **implemented** | `test_device_identity_is_not_taken_from_the_request`, `test_dashboard_identity_comes_from_the_token` |
| Missing identity fails closed | **implemented** | `test_missing_identity_does_not_become_the_owner` |
| Unauthenticated request sets no actor | **implemented** | `test_unauthenticated_request_sets_no_actor` |
| Context resets after success and exception | **implemented** | `test_context_resets_after_success`, `test_context_resets_after_an_exception` |
| No identity leakage between threads/tasks | **implemented** | `test_concurrent_threads_do_not_share_identity`, `test_concurrent_async_tasks_do_not_share_identity`, `test_two_devices_report_their_own_identity_concurrently` |
| Background work does not inherit owner | **implemented** | `test_background_thread_does_not_inherit_the_actor`, `test_an_authorised_continuation_carries_the_actor_it_was_given` |
| Local owner authorization unchanged | **implemented** | `test_local_owner_still_works`, `test_local_owner_still_needs_approval_for_a_high_risk_action` |
| Internal agents unchanged | **implemented** | `test_an_agent_keeps_its_own_assignment` |
| Device cannot obtain owner privileges | **implemented** | `test_a_mobile_device_is_never_the_local_owner`, `test_a_device_cannot_grant_itself_owner_by_dropping_the_actor` |
| Explicit assignment overrides the surface role | **implemented** | `test_an_explicit_assignment_overrides_the_surface_role` |
| WhatsApp identity after the allow-list | **implemented** | `test_whatsapp_identity_is_established_only_after_the_allowlist` |
| Approval records the authenticated device | **implemented** | `test_approval_records_the_authenticated_device`, `test_whatsapp_decision_is_attributed_to_the_contact` |
| Approval row and event agree | **implemented** | `test_approval_row_and_its_security_event_agree`, `test_a_denial_is_attributed_too` |
| Audit rows name the actor | **implemented** | `test_a_new_event_carries_the_authenticated_actor`, `test_a_local_owner_event_records_the_owner` |
| Enrollment/renewal/revocation audited | **implemented** | `test_renewal_rotates_the_token_and_audits_the_device`, `test_enrollment_is_audited_without_the_pairing_code`, `_audit_revocation` |
| Tokens and pairing codes never audited | **implemented** | `test_renewal_rotates_the_token_and_audits_the_device`, `test_enrollment_is_audited_without_the_pairing_code` |
| Idempotent schema migration | **implemented** | `test_migration_is_idempotent` |
| Old audit rows stay readable | **implemented** | `test_legacy_rows_stay_readable_and_verifiable` |
| Historical archives still verify | **implemented** | `test_an_archive_without_actor_columns_still_verifies` |
| Merkle integrity incl. actor identity | **implemented** (versioned hash) | `test_actor_identity_is_covered_by_the_chain_hash`, `test_a_new_archive_keeps_actor_identity_and_verifies` |
| Expiry refusal as its own audit event | **not implemented** | a rejected expired/revoked token returns 401 and writes no event |
| Per-device role management UI | **not implemented** | `nico rbac assign mobile:<device-id> <role>` |
