# NICO Implementation Roadmap

Phases are sequential. A phase is only complete when its functionality is
implemented, tested, executed and documented — file existence is not evidence.

Phase numbers here (`P00`–`P15`) are this roadmap's own delivery phases. The
status table in `NICO_IMPLEMENTATION_PROGRESS.md` uses different row numbers
(`S00`–`S19`); the two are joined by the cross-reference in that document and by
`NICO_REQUIREMENTS_TRACEABILITY.md`. Neither set is renumbered, because both are
historical records.

## Phase 0 (P00) — Baseline audit  ✅ complete

Deliverables: this document set, a reproducible baseline run and a failure
classification proving which failures pre-date NICO.
Evidence: `NICO_BASELINE_AUDIT.md` §4.

## Phase 1 (P01) — Foundation and NICO integration  ✅ complete

Implemented:

- `openjarvis/nico/` package (identity, profile, health, CLI).
- `nico` console script; `jarvis` retained as the compatibility alias.
- `[nico]` configuration section inside the existing `config.toml`.
- NICO persona applied only to the *default* system prompt.
- Local-first enforcement (cloud engines refused unless explicitly authorised).
- Health checks with `ok/warn/fail/skipped` semantics and a non-zero exit code.
- Startup banner and `--version`/help identity switch.
- Profile activation logged under the `openjarvis.nico` logger.

Acceptance evidence: `uv run pytest tests/nico` → 72 passed; regression parity
with the baseline suites (61 failed / 2,790 passed / 188 skipped, identical to
unmodified code).

Not done in this phase: clean-machine installation test, PyO3/desktop builds
(no Rust toolchain on this host).

## Phase 2 (P02) — Universal permission and action gateway  ✅ complete (local)

Implemented in `security/permission_gateway.py`, wired into
`ToolExecutor.execute()` and inherited process-wide:

risk classification, approval requests with TTL, single-use consumption,
confirmation codes for critical actions, standing allow/deny rules,
revocation scopes, Merkle-chained auditing, fail-closed error handling, and
CLI management (`nico permissions …`).

Adversarial coverage proves the gate cannot be bypassed through a plain
executor, a lazily created executor, the direct-operation helper, an
interactive confirmation, approval replay, cross-agent approval reuse, or a
raising gateway.

Still open for this phase (not required to gate local tool dispatch):

- remote approval transport (mobile/Telegram) — depends on Phases 10/13;
- an approval UI in the desktop/web client;
- policy files mapping organisational roles to risk thresholds.

## Phase 3 (P03) — Memory and personalisation  ✅ complete

Implemented on top of the existing `FactStore` (no second database):

- `openjarvis/nico/memory.py` — scoped `NicoMemory`: kinds
  (`fact`/`preference`/`project`/`summary`), `user:<id>` and `project:<name>`
  scopes, ranked recall (lexical + recency + kind, optional semantic scorer),
  extractive conversation summaries, correction, deletion by id/scope/all,
  export/import, hash-verified backup/restore and stats.
- `memory/store.py` — `Fact` gained optional `kind`/`scope`/`updated_at`
  metadata (legacy rows unaffected); `FactStore.add_entry/update/remove` were
  added with safe defaults and atomic implementations in `LocalFactStore`
  (cross-process locked, dedupe now scoped).
- `openjarvis/security/memory_privacy.py` — deterministic credential detector
  (API keys, GitHub/Slack/Stripe/Google/AWS tokens, private keys, JWTs,
  credentialed URLs, labelled passwords, Luhn-valid card numbers) with a
  process-wide enforcement flag.
- Enforcement wired into all three write paths: `NicoMemory`, the
  `memory_manage` agent tool and the automatic `MemoryService` extractor.
- `[nico] user_id` and `[nico] memory_privacy_enabled` config keys; the CLI
  and API now share one personal scope.
- `nico memory personal|recall|export|import|backup|restore` commands.

Acceptance evidence: 48 memory tests (`tests/nico/test_memory.py`), 122 NICO
suite tests passing, regression parity on `tests/memory tests/tools`
(41 failed / 1,208 passed / 59 skipped, identical to the untouched tree — all
41 are the missing native `openjarvis_rust` backend), and a live CLI run of
store → list → recall → export → backup → purge → restore.

Not done: embedding-backed retrieval is available only when a caller injects a
semantic scorer (the native memory backend cannot be built on this host), and
memory contents are not yet encrypted at rest (Phase 14 encrypts backups,
not the live database).

## Phase 4 (P04) — Voice and audio  ✅ complete (local surface)

Implemented:

- `openjarvis/nico/voice.py` — the voice policy layer: wake-word matching
  (normalized phrase + explicit mishearing variants, no fuzzy invention),
  push-to-talk chord parsing and a terminal key listener, the `[nico]` voice
  profile (voice, backend, speed, wake word, hotkey), local-only refusal of
  cloud TTS backends, real PortAudio device enumeration and a speech status
  report for health.
- `openjarvis/nico/voice_session.py` + `nico voice` — a hands-free loop:
  wake word (default) or `--push-to-talk`, real STT, a normal local-model turn
  with the NICO persona, and a spoken reply. `--devices`, `--once`,
  `--no-wake-word` and `--no-speak` are supported.
- `speech/_tts_discovery.voice_preferences` now prefers `[nico] voice`, and
  `get_tts_backend` accepts an allow-list so a local-only NICO cannot fall
  through to OpenAI/Cartesia/ElevenLabs.
- `cli/_voice_chat` — recorded speech is wake-word gated when the NICO profile
  requires it, and `speak()` asks the permission gateway for
  `text_to_speech` (denial or gateway failure means silence).
- `cli/chat_cmd` — `--wake-word/--no-wake-word` for one session.
- `[nico] voice_backend` and `wake_word_required` config keys; the example
  config and `nico health`'s speech check were updated.
- Fixed a Phase 1 defect found here: `LOCAL_ENGINES` listed `llama_cpp` while
  the engine registry registers `llamacpp`, so a local llama.cpp install was
  refused as if it were a cloud provider. A refused configuration now also
  prints a message instead of a traceback.

Acceptance evidence: 42 voice tests (`tests/nico/test_voice.py`) and the 2
config tests added for the engine alias and CLI error path; NICO suite **166
passed**; live run on this machine — `nico voice --devices` listed 16 input /
21 output devices, `nico health` reported `ok` for speech with those counts,
Kokoro synthesized 5.03 s of audio (241,244 bytes WAV) which faster-whisper
transcribed back as "Nico voice check the quick brown fox jumps over the lazy
dog", a real portaudio capture produced a 0.96 s WAV (RMS 0.5 — silence), a
real `qwen2.5:3b` turn answered "I am NICO, running locally on your own
computer." and the reply was spoken, and with `auto_approve_max_risk =
"read-only"` the same call was blocked with a pending `text_to_speech`
approval and no audio.

Not done: a wake-word conversation driven by a human speaking into the
microphone (the round-trip was verified with synthesized speech), barge-in /
interrupt-while-speaking, per-device selection (`nico.voice_device`), cloud TTS
voices under `local_only = false`, and the desktop UI's voice controls. A
refused push-to-talk run without a TTY exits 1 with a clear message.

## Phase 5 (P05) — Local AI orchestration  ✅ complete (local surface)

Implemented:

- `openjarvis/nico/models.py` — a thin lifecycle over the existing engine and
  model catalog: discovery of installed models with exact Ollama size,
  quantization and parameter metadata; a conservative RAM/VRAM/unified-memory
  fit estimate; disk-space preflight; pull, switch and unload; and persistence
  of a switch in both `[nico] default_model` and `[intelligence]
  default_model` without disturbing the rest of `config.toml`.
- Gateway enforcement — `model_pull` is **high**, `model_switch` **medium** and
  `model_unload` **low**. A pull or switch without approval never touches the
  network, the engine or `config.toml`; the pending approval names the exact
  model and current model. `<tool> model pull` now uses the lifecycle while NICO
  is active, and `model status`, `model use` and `model unload` were added to
  the existing `model` group.
- Agent binding — `BaseAgent._ensure_nico_model()` is called at the start of
  `OrchestratorAgent.run()` and `NativeReActAgent.run()`. When NICO is active,
  a missing or oversized model raises a clear error before inference; it never
  substitutes a different model and never falls back to a cloud engine. When
  NICO is inactive the hook is a no-op.
- `[nico] model_memory_guard` (default true) and `model_disk_reserve_gb`
  (default 2.0) were added; `nico health` now includes a `model_lifecycle`
  check and reports whether the selected model is installed and fits.
- Fixed an integration defect found during live use: `ask` wraps the engine in
  `GuardrailsEngine` and `InstrumentedEngine`, so the first lifecycle version
  could not read Ollama's exact model size and underestimated a 12B model. The
  lifecycle now unwraps decorator engines before reading metadata; the live
  oversized-model refusal works through the full CLI path.

Acceptance evidence: 13 new lifecycle tests (`tests/nico/test_models.py`),
including wrapper unwrapping, exact size, fit refusal, pull/switch approval,
single-use approval, persistence and both agent bindings; NICO suite **179
passed at that phase** (192 after Phase 6). Live on this machine with a temporary `OPENJARVIS_HOME`:
`model status` reported `qwen2.5:3b` at 1.8 GB needing about 3.6 GB of 9.4 GB
available on CPU, and `gemma4:12b` at 7.0 GB needing about 9.6 GB — correctly
`fits: false`; `model use` was blocked as a medium action with a pending
approval, then succeeded after approval; `model pull qwen2.5:0.5b` was blocked
as a high action, the request was denied, and no download occurred; `model
unload gemma4:12b` released the model; `nico health` reported 11 ok / 0 fail
including `model_lifecycle`; and `ask -a orchestrator --tools calculator`
completed a real two-step task on `qwen2.5:3b` — calculator twice, 391 then
410, with `turns: 2` and two successful tool results. `ask -a native_react`
with `gemma4:12b` was refused before inference, proving the wrapper-aware
guard on the CLI path.

Not done: an actual large-model download (the gated denial path was verified,
not a new model pull); adaptive per-task model selection beyond the existing
router/complexity helpers; live multi-step reliability for `native_react` on a
3B model (it succeeded once with two calculator calls, then produced a
single-call answer with an invented final value on a repeat — the orchestrator
is the verified live path, and both agents share the same lifecycle guard);
per-model context/VRAM tuning; and automatic rollback to a previously active
model after a failed switch.

## Phase 6 (P06) — Windows desktop automation  ✅ complete (Windows local surface)

Implemented:

- `openjarvis/nico/desktop.py` — constrained Windows policy and operations:
  read-only host/disk/screen information, visible-window enumeration through a
  fixed PowerShell query, primary-screen capture, and document/folder opening.
  Opening is restricted to an allow-list of document and media suffixes, refuses
  sensitive files, and refuses paths outside `security.allowed_dirs`; protected
  locations such as `C:\\Windows` still escalate to critical at the gateway.
- `openjarvis/tools/desktop.py` — four registered tools: `desktop_system` and
  `desktop_windows` are read-only; `desktop_screen` and `desktop_open` are
  medium-risk actions with canonical `desktop:read`, `screen:capture` and
  `desktop:control` capabilities.
- `nico desktop info|windows|screen|open` commands. The CLI authorizes through
  the same gateway as `ToolExecutor`, so a denied request never reaches the
  operation. `ask --screen` now uses `capture_for_ask()` and is subject to the
  same opt-in and gateway checks.
- Screen awareness is opt-in (`[nico] screen_awareness`, default `false`). A
  NICO profile refuses `desktop screen` and `ask --screen` before capture when
  it is off; turning it on still requires a medium-risk approval per capture.
- Windows-specific destructive patterns were added to the gateway
  (`Clear-Disk`, `Format-Volume`, `Initialize-Disk`, `Remove-Partition`,
  `Stop-Computer`, `Restart-Computer`, Defender preference changes,
  `wmic … delete`, `sc delete`, `rd /s`), and `~\.openjarvis` joins the
  protected write paths.
- The screen-capture destination is passed through `NICO_CAPTURE_PATH` rather
  than interpolated into the PowerShell command text, removing a command
  injection path. Empty desktop paths are rejected.

Acceptance evidence: 192 NICO tests pass; the data-boundary audit classifies
all four desktop tools (201 passed, 4 skipped); full regression is the same 61
pre-existing environment-bound failures with **2,799 passed / 188 skipped**.
Live on this Windows 11 host: `desktop info` reported 8 CPUs, one 1536×864
monitor and 235.84 GB free; `desktop windows` returned four real visible
windows; `desktop screen` refused with awareness off, then after enabling it
created a medium-risk pending request, and after approval produced a
1536×864 PNG (164,532 bytes); `ask --screen` with awareness on created a
separate `nico.ask` pending request instead of capturing, and with awareness
off refused cleanly; `desktop open C:\\Windows\\System32\\notepad.exe` was
classified critical because of the protected path, while a user-space `.exe`
was medium then refused by the tool after approval. `nico health --no-network`
reported 9 ok / 0 warn / 0 fail / 2 skipped with `desktop: ok`.

Not done: mouse/keyboard injection, click/type/focus operations, multi-monitor
selection, UAC elevation, and launching a GUI document during acceptance. The
Windows `subprocess_sandbox` still uses POSIX process-group calls, so its
pre-existing failures remain; desktop operations do not depend on it.

## Phase 7 (P07) — Browser automation and research  ✅ complete (local surface)

Implemented:

- **Playwright enabled and exercised.** `uv sync --extra browser` installs the
  package; `python -m playwright install chromium` installed Chromium
  158.0.8127.18 on this host and a real headless browser loaded a public page.
- `openjarvis/security/browser_guard.py` — deterministic URL and request
  policy: only `http`/`https` navigation, no embedded credentials, SSRF
  checking on the initial URL, every subresource request and the final URL
  after redirects. Blocked requests are recorded; allowed DNS results are not
  cached, so DNS rebinding cannot turn a prior allow into a private request.
- The shared Playwright session now launches with downloads disabled and a
  `BrowserGuard` installed. A real `data:` download was cancelled and recorded.
  `BrowserGuard` also cancels the download event itself, so this does not rely
  on a browser default alone.
- DOM/form guards in the existing tools: `browser_type` refuses file-upload
  fields and password fields unless `allow_secret=true`; `browser_click`
  checks a submit control's form action against the SSRF policy before
  clicking. `browser_screenshot` now validates its destination against
  `security.allowed_dirs`, sensitive-file names and protected system/credential
  directories, and is classified **medium** rather than read-only because it
  writes a file.
- `openjarvis/nico/research.py` — citation-aware research over the existing
  `web_search` tool. Search output is parsed into deduplicated, numbered
  HTTP(S) sources; the report uses those numbers in its headings and source
  list, refuses to invent a bibliography when no results are found, and can
  optionally extract text from the top sources through the same SSRF-checked
  fetch path.
- `nico web search|fetch|research` CLI. Search and fetch dispatch through
  `ToolExecutor`, so the permission gateway and the existing prompt-injection
  fencing apply exactly as they do to an agent tool call.
- Prompt-injection fencing was already in `ToolExecutor` for every non-local
  tool. Browser output remains `is_local = False`; a real hostile page returned
  through `browser_navigate` is now covered by an end-to-end scanner test that
  asserts the `[UNTRUSTED EXTERNAL CONTENT]` fence and `injection_flagged=high`.

Acceptance evidence: **218 NICO tests pass** (26 new browser/research tests);
ruff clean on all changed Phase 7 files; the combined NICO + browser +
capability + data-boundary run is **549 passed, 48 skipped**; regression is the
same **61 failed / 2,799 passed / 188 skipped**. Live on this Windows host:
Chromium loaded `https://example.com` (HTTP 200); a form action to
`http://127.0.0.1:9` was refused by the browser/SSRF policy; a loopback image
subresource was aborted by the request guard; password and file-upload fields
were refused; a real download was cancelled; a headless screenshot of
`example.com` wrote a 35,482-byte PNG; and
`nico web research "Python 3.13 release notes" --max-results 3` produced a
report with three numbered sources and matching citations from live search
results.

Not done: browser uploads, CAPTCHA/login automation, persistent cookies or
profiles, an approval UI for screenshots/downloads, and a live GUI screenshot
acceptance run. Downloads are deliberately blocked rather than offered as a
user-approved save flow. Citation research does not synthesize prose with the
local model; it produces a source-grounded report from search results and
optional extracted text.

## Phase 8 (P08) — Google productivity  ✅ complete (local surface)

Implemented:

- `openjarvis/nico/google.py` — validated operations over the existing Google
  connectors: bounded Gmail search; upcoming/search Calendar events;
  accept/decline invitation; Drive metadata search and text-like document
  reads; task listing. No email-send or Drive-write operation was added.
- `openjarvis/tools/google.py` — nine registered tools
  (`google_gmail_search`, `google_gmail_archive`, `google_gmail_trash`,
  `google_calendar_upcoming`, `google_calendar_search`,
  `google_calendar_respond`, `google_drive_search`, `google_drive_read`,
  `google_tasks_list`) with external-output injection fencing.
- Gateway tiers: all reads are **read-only** and auto-approved by the default
  `low` ceiling; archive and Calendar RSVP are **medium**; Gmail trash is
  **high**. Archive, trash and RSVP also set `requires_confirmation`, so no
  write path runs without an explicit approval even outside the NICO profile.
- `nico google gmail {search,archive,trash}`, `nico google calendar
  {upcoming,search,respond}`, `nico google drive {search,read}` and `nico
  google tasks list`. Every command dispatches through `ToolExecutor`, so the
  same gateway and capability checks apply as an agent call.
- Connector additions: `GmailConnector.search_messages`, `list_events`,
  `upcoming_events`, `search_events`, `GDriveConnector.search_files`,
  `read_document`, and `GoogleTasksConnector.list_tasks`. The existing OAuth
  scopes already cover the implemented reads plus Gmail modify and Calendar
  RSVP; Drive remains read-only.
- Data-boundary audit classifies all nine tools as connector-network surfaces.

Acceptance evidence: 23 NICO Google tests plus 7 connector-operation tests
(`tests/nico/test_google.py`, `tests/connectors/test_google_operations.py`)
pass. They cover bounded queries, query escaping, connection refusal, binary
Drive refusal, excluded completed tasks, gateway denial before the tool body,
single-use approval then execution, write risk tiers and real prompt-injection
fencing of email output. The combined NICO + Google connector + OAuth +
data-boundary + connect-CLI run is **503 passed, 5 skipped**; NICO alone is
**241 passed**. Regression is the same **61 failed / 2,808 passed / 188
skipped** (the nine extra passes are the new tools' audit checks). The live
CLI run showed `nico google --help` and a clean
`gmail is not connected. Run `nico connect gmail` first.` refusal.

Not done: no live Google OAuth consent or API call was executed because no
Google account/client credentials were provided on this host. Consequently no
real mailbox read, archive, trash, Calendar RSVP, Drive read or Tasks list was
verified. Gmail send is deliberately absent rather than approximated.

## Phase 9 (P09) — GitHub integration  ✅ complete (local surface)

Implemented:

- `openjarvis/connectors/github.py` — `GitHubConnector` (registered as
  `github`) reuses the notifications connector's token file and adds bounded
  reads for repositories, issues, pull-request files and commits, plus six
  scoped writes. No delete operation exists.
- `openjarvis/nico/github.py` — owner/name and numeric-path validation, bounded
  queries/labels/bodies, a merge-method allow-list and bounded API errors.
- `openjarvis/tools/github.py` — fifteen registered tools
  (`github_list_repositories`, `github_repository`, `github_list_issues`,
  `github_get_issue`, `github_search_issues`, `github_list_pull_requests`,
  `github_get_pull_request`, `github_pull_request_files`,
  `github_list_commits`, `github_comment`, `github_create_issue`,
  `github_set_issue_state`, `github_add_labels`,
  `github_close_pull_request`, `github_merge_pull_request`) with
  external-output injection fencing.
- Gateway tiers: all nine reads are **read-only**; comment, issue creation,
  issue state change, labels and closing a pull request are **medium**;
  merging a pull request is **high**. Every write also sets
  `requires_confirmation`, so no write path runs without an explicit approval
  even outside the NICO profile.
- `nico github repo {list,show}`, `issue
  {list,show,search,create,comment,close,reopen,label}`, `pr
  {list,show,files,comment,close,merge}` and `commit list`. Every command
  dispatches through `ToolExecutor`, so the same gateway and capability checks
  apply as an agent call.
- The Web UI token route validates GitHub tokens through the same `set_token`
  path as the notifications connector.
- Data-boundary audit classifies all fifteen tools as connector-network
  surfaces.

Acceptance evidence: 34 NICO GitHub tests plus 16 connector tests
(`tests/nico/test_github.py`, `tests/connectors/test_github.py`) pass. They
cover repository/number/query/label validation, bounded reads, connection
refusal, gateway denial before the tool body, single-use approval then
execution, write risk tiers, confirmation flags, canonical capabilities,
injection fencing and the CLI group. The combined NICO + connector +
data-boundary + connect-CLI run is **502 passed, 4 skipped**; NICO alone is
**275 passed**. Regression is the same **61 failed / 2,823 passed / 188
skipped** (the fifteen extra passes are the new tools' audit checks). Live CLI
runs showed `nico github --help` (repo/issue/pr/commit groups) and a clean
`github is not connected. Run `nico connect github` first.` refusal.

Not done: no live GitHub token or test repository was available, so no real
repository, issue or pull-request request was executed. Merging was not
performed against GitHub; approval and replay behaviour is verified against
mocked connector calls.

## Phase 10 (P10) — WhatsApp  ✅ complete (local policy surface; login blocked)

Implemented:

- `openjarvis/nico/whatsapp.py` — dual-account routing over the existing
  Baileys channel. Every account has its own auth directory and a
  `user`/`assistant` role; duplicate ids, shared or missing auth directories
  and unknown roles are refused.
- Contact allow-list for both directions: phone numbers are normalized to
  E.164 digits; an empty allow-list denies every contact; group messages are
  denied unless `[nico] whatsapp_allow_groups = true`.
- `openjarvis/tools/whatsapp.py` — `whatsapp_status` (**read-only**) and
  `whatsapp_send` (**high**, `requires_confirmation`, `channel:send`).
- `nico whatsapp {status,contacts,send}`. `send` dispatches through
  `ToolExecutor`, so the CLI cannot skip the gateway.
- Configuration in the same `config.toml`: `[nico] whatsapp_enabled`,
  `whatsapp_allowlist`, `whatsapp_allow_groups` and
  `[[nico.whatsapp_accounts]]` entries.
- Bridge defects found by live execution and fixed: Baileys' default logger
  no longer writes JSON logs into the stdout protocol; reconnects use bounded
  exponential backoff instead of a hot loop; Baileys was updated to
  `7.0.0-rc.14`; and the Python channel resolves the Windows `npm.cmd` shim
  instead of failing with `FileNotFoundError`.
- Data-boundary audit classifies `whatsapp_send` as a channel-outbound surface
  and `whatsapp_status` as a local-access tool.

Acceptance evidence: 41 NICO WhatsApp tests pass. They cover contact
normalization, empty-allow-list denial, group gating, dual-account routing,
per-account auth requirements, message bounds, inbound filtering, risk tiers,
confirmation flags, gateway denial before the channel factory, single-use
approval then execution, and TOML account parsing. NICO alone is **316
passed**; the combined NICO + data-boundary + connect-CLI run is **524 passed,
4 skipped**. Regression is the same **61 failed / 2,827 passed / 188 skipped**.
Live runs: `nico whatsapp --help`; `status` (disabled, empty allow-list,
default account); `send` denied pending a high-risk approval; after approving
that request, the policy layer refused with `WhatsApp is not enabled`. The
bridge compiles cleanly (`tsc --noEmit` and `npm run build` exit 0), emitted a
real `{"type":"qr"}` event, and the Python `WhatsAppBaileysChannel` received
that QR and disconnected cleanly.

Not done: no WhatsApp account was linked because scanning the QR needs the
user's phone, so no live message was sent or received and the allow-list was
not exercised against a real account. Login remains a user step.

## Phase 11 (P11) — Shopping and Home Assistant  ✅ complete (offline acceptance)

Implemented:

- `openjarvis/connectors/home_assistant.py` — local REST access with a
  long-lived token stored in `credentials.toml`. Reads every entity state,
  one entity, the service catalogue and calls one service. Entity states are
  normalized into the shared `Document` shape with bounded scalar attributes.
- `openjarvis/nico/home_assistant.py` — entity-id and service validation, a
  small per-domain payload allow-list with bounded values, and two separate
  risk tiers:
  - **medium**: lights, switches, input booleans, fans, media players, covers,
    climate, scenes and scripts;
  - **high**: locks and alarm panels, reachable only through the separate
    `home_assistant_lock` tool, so a medium-risk approval can never unlock a
    door. Lock/alarm calls accept no payload, so codes are never sent.
- `openjarvis/tools/home_assistant.py` — `home_assistant_status`
  (**read-only**), `home_assistant_control` (medium, confirmation), and
  `home_assistant_lock` (high, confirmation).
- `openjarvis/connectors/shopping.py` — read-only Amazon Product Advertising
  API 5.0 (AWS SigV4) and Flipkart Affiliate API search/product lookup.
- `openjarvis/nico/shopping.py` and `openjarvis/tools/shopping.py` — validated
  queries, provider selection, bounded results, and two **read-only** tools:
  `shopping_search` and `shopping_product`.
- `nico home {setup,status,control,lock}` and `nico shop {search,show}` dispatch
  through `ToolExecutor`. `nico home setup` verifies `GET /api/` before saving
  the URL and token.
- Capability, risk, credential and data-boundary registries classify all five
  tools; Home Assistant and shopping outputs are non-local and injection-fenced.

No cart or purchase action exists. Amazon and Flipkart expose no public cart or
checkout API for this use; automating checkout would require storing payment
credentials and working around bot protections. `shopping_search` and
`shopping_product` return product URLs so checkout remains a manual browser
action. The roadmap's earlier "cart/purchase" note is therefore deliberately
not implemented rather than simulated.

Acceptance evidence: 53 new NICO tests across
`tests/nico/test_home_assistant.py` and `tests/nico/test_shopping.py`, plus 15
connector tests. They cover entity/service/payload validation, medium/high
separation, lock payload refusal, read filtering, provider selection, query and
item-id bounds, Amazon signing, Flipkart parsing, gateway denial before any
connector call, single-use approvals, capabilities, boundary classes, injection
fencing and both CLI groups. NICO alone is **369 passed**; the combined NICO +
connector + data-boundary + connect run is **592 passed, 4 skipped**. Regression
is the same **61 failed / 2,832 passed / 188 skipped**. Live CLI: `home
status` and `shop search` exit 1 with setup/credential instructions; `home
control` exits 1 with a medium approval request, approving it and retrying
consumes the approval and then refuses at the unconnected connector.

Not done: no Home Assistant instance or Amazon/Flipkart API keys were available
on this host, so no live entity was read or controlled and no live catalogue was
queried. Those paths are verified against mocked HTTP only.

## Phase 12 (P12) — Scheduler and autonomy  ✅ complete (local surface)

Implemented:

- `nico/autonomy.py` turns `auto_approve_max_risk` into an autonomy tier
  (`observe`, `assist`, `delegate`, `trusted`, `unrestricted`) and refuses a
  task whose declared tools exceed it, naming the tool and its risk.
- `nico/scheduler.py` — `NicoTaskScheduler` over the existing `TaskScheduler`
  and `SchedulerStore`. Tasks persist in SQLite; creation validates the schedule
  type/value, prompt size, tool count and autonomy; execution marks the task
  `running`, logs the run, coerces structured agent output to JSON text and
  advances `next_run`. A task outside the tier is paused with a reason instead
  of waiting for an approval nobody can answer overnight.
- Overnight notification filtering: `quiet_hours_enabled`,
  `quiet_hours_start`, `quiet_hours_end` and `timezone` hold notifications
  until the window ends. `nico autonomy inbox|flush` inspect and release them;
  held notifications are persisted, so a restart does not drop them.
- Restart recovery: `recover()` returns crashed `running` tasks to the queue;
  `nico autonomy tick` recovers before polling and `nico autonomy start`
  recovers on launch.
- `nico autonomy add|status|tick|inbox|flush|start` on the shared CLI group;
  `SchedulerStore` gained one additive deferred-notification table; the
  `[nico]` profile validates the window and timezone at load time.

Acceptance evidence: 64 new tests (`tests/nico/test_autonomy.py`, **64
passed**). NICO is **433 passed**; the combined NICO + connector +
data-boundary + connect run is **656 passed, 4 skipped**. Regression is the same
**61 failed / 2,832 passed / 188 skipped**. Ruff is clean on every changed
file. Live on this machine (temporary NICO home, Ollama `qwen2.5:3b`):
`autonomy add` → `autonomy tick` ran the task to completion (reply "autonomy
ready"), logged the run and delivered its notification. A task interrupted
mid-run was recovered by the next tick and then completed. A task naming
`home_assistant_lock` (high) was paused unexecuted with exit 1. With quiet
hours `00:00–23:59`, a real run's notification stayed held until 23:59 and
`autonomy flush` delivered it.

Not done: notifications are delivered to the local logger/inbox by default;
this phase does not push to a phone or messaging channel. A task never waits
for an approval it cannot receive — it pauses, and the user must raise
`auto_approve_max_risk` or resume it explicitly. No multi-day daemon soak test
was run.

## Phase 13 (P13) — Mobile access (web app + WhatsApp chat)  ✅ complete (local surface)

Native clients were blocked by the missing iOS/Android toolchains, so mobile
access is delivered as two surfaces that share one implementation:

* `nico/mobile.py` — `PairingStore` (SHA-256 digest only, `0600` file,
  constant-time compare, lockout after 8 failures), `MobileConversationStore`
  (SQLite history per thread), `NicoMobileChat` (the normal `SystemBuilder`
  system, prior messages replayed, approvals relayed without their
  confirmation codes) and `WhatsAppChatBridge` (allow-list, de-duplication,
  commands, replies chunked under WhatsApp's 4096-character limit).
* `nico/mobile_web.py` — a standard-library `http.server` PWA at `/m/` with
  chat, history/reset, an approval inbox and a service worker. No FastAPI,
  uvicorn or Node dependency; binds loopback by default, requires the pairing
  code on every `/v1/mobile/*` call and refuses cross-origin POSTs.
* `nico mobile pair|status|web|whatsapp`. WhatsApp commands: `/status`,
  `/approvals`, `/approve <id> [code]`, `/deny <id>`, `/reset`, `/help`.

Evidence on this machine: a code was paired, `nico mobile web` served the app,
an unpaired request got 401, two real `qwen2.5:3b` turns completed with history
replayed, a high-risk `whatsapp_send` approval was listed without its
confirmation code and approved through the mobile API (`decided_by=mobile-web`),
and a bridge run ignored a stranger, answered a duplicate message id once and
returned the `/status` and `/approvals` replies.

Not done: no native iOS/Android app; the WhatsApp bridge was exercised through
the real policy, chat and reply code with a stub Baileys channel because no
phone was linked. LAN access needs `nico mobile web --allow-network` and is
plain HTTP even on a tailnet (Phase 14 restricts where NICO binds, not how
the transport is encrypted). A model turn whose tool needs
approval returns the approval requirement in the reply instead of blocking the
turn.

## Phase 14 (P14) — Remote access, backup, reliability  ✅ complete (local surface)

Implemented:

* `nico/remote.py` — `evaluate_bind` refuses wildcard and LAN binds unless
  they were requested, accepts a tailnet address only when Tailscale reports
  it, and enforces `remote_tailscale_only`; `tailscale_report` reads
  `tailscale status --json` and says "not installed" rather than inventing a
  private network; `DeviceRegistry` issues one revocable SHA-256-digest token
  per device, and the mobile web API accepts either a device token or the
  pairing code;
* `nico mobile web --tailscale` binds the detected tailnet IPv4 and refuses
  when none exists; `nico remote status|check|devices {list,issue,revoke}`
  exposes the policy without opening a listener;
* `nico/backup.py` — encrypted state archives: consistent SQLite snapshots
  (backup API), a hashed ZIP manifest, AES-256-GCM under a scrypt-derived key
  when a passphrase file is supplied, Windows DPAPI otherwise, and a restore
  that decrypts, verifies every hash, refuses to overwrite without `--force`,
  drops stale `-wal`/`-shm` files and re-hashes what it wrote;
* `nico backup create|inspect|verify|restore`.

Evidence on this machine: `remote status` reported "not installed" and the
real local addresses; wildcard and LAN-without-opt-in binds were refused while
loopback and a tailnet address were allowed; a device token authenticated a
chat turn through real Ollama, was revoked, and then got 401 while the pairing
code kept working; an AES backup of seven state files was created, inspected,
verified, restored into a fresh home, and the restored pairing file accepted
the original code; a DPAPI backup restored the same way; a wrong passphrase and
a flipped ciphertext byte were both refused with `InvalidTag`; a second restore
without `--force` was refused.

Not done: Tailscale is not installed on this host, so no live tailnet bind or
phone-over-Tailscale request was executed; DPAPI archives only open for the
same Windows user on the same machine; there is still no process sandbox
(Phase 6's in-process limitation stands); no multi-day soak or network-loss
drill was run.

## Phase 15 (P15) — Deployment and release  ✅ complete (local surface)

`nico install` provisions and inspects one machine without administrator
rights. It extends the existing `deploy/windows` scaffolding instead of
replacing it: the PowerShell bootstrap still owns uv, the environment and the
networked steps, while the Python installer owns everything that must be
idempotent, reported and reversible.

* `status` reports Python, uv, Ollama CLI/service, model, config, data
directory, backup ciphers, the `nico` shim, the logon task and the startup
entry — each with the command that fixes it — and exits 1 while a required
check is not ready.
* `apply --yes` writes a local-first config and the shim (idempotent, refuses
to replace either without `--force`). The per-user ONLOGON task (`--service`),
`--startup` entry and model pull (`--pull`) happen only when asked; `--dry-run`
prints the exact steps and changes nothing.
* `uninstall --yes` removes the shim, task and startup entry and keeps state.
`--purge` deletes state only after refusing an unowned, shallow or home
ancestor path, and reports a delete it could not perform instead of crashing.
* `update` reports the checkout revision and, with `--apply`, refuses a dirty
tree, then pulls `--ff-only` and resyncs.
* `deploy/windows/nico-install.ps1` checks uv, creates the environment and
calls `nico install apply`; `-DryRun` is the safe default path.

Live on this host: `status` reported uv/Ollama/model/ciphers ok and config/shim
missing; `apply` wrote config and shim under a temporary root and the shim ran
`nico --help`; `uninstall` kept state, and `--purge` deleted it; the PowerShell
bootstrap completed a `-DryRun` end to end. Registering the logon task on this
real machine was **not** executed — the command is built and tested against a
fake runner, and creating it is a deliberate user action.
Two real defects were found live and fixed: `load_config` installed the
gateway, whose open `approvals_gateway.db` made `--purge` fail with `WinError
32` (the installer now reads TOML directly and releases handles), and
PowerShell 5.1 mis-parsed the non-ASCII dashes in the bootstrap script.

## Critical path

`3 → 4 → 5 → 6/7 → 8/9/10 → 11 → 12 → 13 → 14 → 15`

Every phase is implemented on the local surface this machine can verify; the
remaining work is external verification (clean machine, live logon session,
account services, Tailscale, native toolchains) and hardening, listed in §8 of
`NICO_FINAL_ACCEPTANCE_REPORT.md`.

External dependencies that block verification (not implementation): Google
OAuth account, GitHub test repo, WhatsApp accounts, Home Assistant instance,
audio hardware, iOS/Android toolchains, Rust toolchain, Tailscale.
