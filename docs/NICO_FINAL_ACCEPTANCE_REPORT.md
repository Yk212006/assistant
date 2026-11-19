# NICO Final Acceptance Report

**Verdict: NOT RELEASE-READY.** Phases 0–12 are implemented and tested
(voice, model orchestration, the Windows desktop surface, browser/research,
Google Workspace, GitHub, WhatsApp, Home Assistant and read-only shopping on
their local/offline surfaces, plus scheduled autonomy on the local surface).
Phases 13–15 are not implemented, and live
Google OAuth/API, GitHub API, WhatsApp account and home/shopping service
acceptance remain blocked.
The launch checklist in the assignment therefore cannot be satisfied yet, and
this report does not claim otherwise.

- Date: 2026-11-19
- Baseline commit: `6cb61b9`
- Working branch: `nico/phase-0-2-foundation`
- Host: Windows 11, Intel Core i5-1155G7, 15.7 GB RAM, Python 3.11.9, uv 0.13.9,
  Ollama 0.40.16 (running, `qwen2.5:3b` installed), no Rust toolchain.

## 1. Phase results

| Phase | Result | Tests executed | Failed | Skipped | Blocked |
|---|---|---|---|---|---|
| 0 Baseline audit | **Complete** | `tests/cli tests/tools tests/security tests/core` on unmodified code | 61 (all pre-existing) | 188 | 0 |
| 1 Foundation & identity | **Complete** | `tests/nico` + live CLI/inference | 0 | 0 | clean-install test, desktop build |
| 2 Permission gateway | **Complete (local surface)** | `tests/nico` incl. adversarial set | 0 | 0 | remote/mobile approval transport |
| 3 Memory & personalisation | **Complete (local surface)** | 48 memory tests + live CLI run | 0 | 0 | embedding backend, encryption at rest |
| 4 Voice & audio | **Complete (local surface)** | 42 voice tests + live audio round-trip | 0 | 0 | human-voice session, barge-in, per-device selection |
| 5 Local AI orchestration | **Complete (local surface)** | 13 model lifecycle tests + live gated switch/pull/unload + real two-tool orchestration | 0 | 0 | real large-model download, adaptive selection, native ReAct reliability |
| 6 | Windows desktop automation | **Complete (Windows local surface)** | desktop policy tests + live info/windows/screen/approval/refusal runs | 0 | 0 | mouse/keyboard injection, multi-monitor, UAC |
| 7 | Browser automation & research | **Complete (local surface)** | 26 browser/research tests + live Chromium/DOM/download/SSRF/screenshot and 3-source research runs | 0 | 0 | uploads, CAPTCHA/login, persistent profiles, GUI screenshot, model-synthesized prose |
| 8 | Google productivity | **Partial (offline)** | 23 NICO Google tests + 7 connector-operation tests + live CLI help/not-connected refusal | 0 | 0 | live OAuth/API account, email send (deliberately absent) |
| 9 | GitHub integration | **Partial (offline)** | 34 NICO GitHub tests + 16 connector tests + live CLI help/not-connected refusal | 0 | 0 | live GitHub token/test repository |
| 10 | WhatsApp | **Partial (policy + bridge)** | 41 NICO WhatsApp tests + compiled bridge with live QR handshake + live CLI/approval runs | 0 | 0 | linked WhatsApp account, live send/receive |
| 11 | Shopping & Home Assistant | **Partial (offline)** | 53 NICO tests + 15 connector tests + live CLI/approval runs | 0 | 0 | Home Assistant instance, Amazon/Flipkart API keys |
| 12 | Scheduler & autonomy | **Complete (local surface)** | 64 autonomy tests + live Ollama run, crash recovery, blocked-task pause and quiet-hours hold/flush | 0 | 0 | push notifications to a phone, multi-day daemon soak |
| 13 | Mobile access (web + WhatsApp) | **Complete (local surface)** | 99 mobile tests + live paired web app (two real `qwen2.5:3b` turns, replayed history, approval decided) + live bridge run against a stub channel | 0 | 0 | native iOS/Android clients, linked WhatsApp account, LAN/Tailscale transport |
| 14 | Remote access, backup, reliability | **Complete (local surface)** | 76 tests + live bind refusals/allowances, live device token issue→use→revoke, live AES and DPAPI backup→restore into fresh homes | 0 | 0 | live Tailscale bind (not installed here), process sandbox, multi-day soak |
| 15 | Deployment & installer | **Complete (local surface)** | 43 installer tests + live status/dry-run/apply/shim execution/uninstall/purge in a temporary root + PowerShell bootstrap `-DryRun` | 0 | 0 | real logon-task registration, clean-machine install |

NICO suite: **651 passed, 0 failed, 3 skipped** (`uv run pytest tests/nico -q`;
the skips are the POSIX `0600` file-mode assertions, which Windows cannot
express).

Regression parity (same suites, same machine):

| Code base | Failed | Passed | Skipped |
|---|---|---|---|
| Unmodified `6cb61b9` (`cli tools security core`) | 61 | 2,790 | 188 |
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
| Unmodified `6cb61b9` (`memory tools`) | 41 | 1,208 | 59 |
| With NICO memory changes, same suites | 41 | 1,208 | 59 |

No OpenJarvis test was deleted, weakened or skipped, and no baseline failure was
introduced by this work: the Phase 7 run fails exactly the same 61 tests as the
unmodified tree. The extra passes are the newly parameterized desktop-tool
classification checks, the speech-extra test that the installed extras make
runnable, and — in Phase 14 — eight signing tests enabled by installing the
already-declared `security-signing` extra for backup encryption. `tests/cli/test_preset_bind.py` is excluded from the regression
command because the uninstalled `server` extra makes it fail at collection on
this host, exactly as it did in the baseline.

## 2. What was actually executed (evidence)

| Verification | Command | Result |
|---|---|---|
| NICO suite | `uv run pytest tests/nico -q` | 651 passed, 3 skipped |
| Lint | `uv run ruff check …` | clean |
| Regression | `uv run pytest tests/cli tests/tools tests/security tests/core -q` | identical to baseline |
| Entry point | `uv run nico --version` | `nico, version 0.0.1.dev4+unknown.g6cb61b9e2…` |
| Identity | `uv run nico --quiet about` | `NICO — Your personal AI, on your own hardware.` / `ollama / qwen2.5:3b (local-only)` / `NICO profile: enabled` |
| Health (live) | `uv run nico --quiet health --no-network` | 9 ok, 0 warnings, 0 failures, 2 skipped (Ollama probe and model lifecycle skipped) |
| Local inference | `uv run nico --quiet ask "…state your name…"` | `I am NICO, running locally on your computer.` |
| Real tool gating | real `shell_exec` tool through `ToolExecutor` | denied (high) → approved → executed `nico-gate-ok` → replay denied → `rm -rf /` classified critical and denied |
| Memory store/list/recall | `nico memory personal`, `nico memory recall coffee` | 3 scoped entries listed (`user:yatin`), preference + summary ranked for "coffee" |
| Memory export → backup → purge → restore | `nico memory export|backup|restore` | 3 exported, 3 backed up (sha256), 3 purged, 3 restored from a verified backup |
| Mobile pairing | `nico mobile pair --json` | code created; the file stores only its SHA-256 digest |
| Mobile web app (live) | `nico mobile web` + curl | unpaired request 401; paired status; two real `qwen2.5:3b` turns with history replayed; high-risk approval listed without its code and approved (`decided_by=mobile-web`) |
| WhatsApp chat bridge (live policy + model, stub channel) | bridge script over the real `NicoWhatsApp`/`WhatsAppChatBridge` | stranger ignored (0 replies), allow-listed reply `whatsapp ready`, duplicate message id answered once, `/status` and `/approvals` replies |
| Installer status (live) | `nico install status` | Python/uv/Ollama CLI/service/model/ciphers reported ok, config and shim `missing`, task `skipped`; exit 1 with the remedy for each |
| Installer provisioning (live, temporary root) | `NICO_INSTALL_ROOT=… OPENJARVIS_HOME=… nico install apply --yes` | `--dry-run` planned two steps and wrote nothing; apply wrote `config.toml` and `nico.cmd`; the generated shim ran `nico --help`; status then reported config and shim ok |
| Installer removal (live, temporary root) | `nico install uninstall --yes [--purge]` | without `--purge` state was kept (`config.toml`, `approvals_gateway.db`, `audit.db` still present); with `--purge` the state directory was deleted and the command exited 0 |
| Installer refusal (live) | `nico install apply` without `--yes` | exit 1, `refusing to change this machine without --yes`, nothing written |
| Windows bootstrap (live) | `powershell -File deploy/windows/nico-install.ps1 -DryRun` | checked uv, found the repository, ran `uv run … nico install apply --dry-run`, printed the plan, exit 0 |
| Final end-to-end sweep (fresh home) | `NICO_INSTALL_ROOT=… OPENJARVIS_HOME=… nico install apply --yes`, then `install status`, `about`, `health --no-network`, `ask`, `memory personal`, `permissions pending`, `mobile pair`, `backup create/verify` | apply exit 0; `install status` `ready: true` (9 ok, task/startup optional); health 9 ok / 0 warning / 0 failure / 2 skipped; real `qwen2.5:3b` turn answered `Ready`; memory and permissions exit 0; `mobile pair` refused while mobile was off with the exact fix, then paired after `nico config set nico.mobile_enabled true`; encrypted backup of 9 state files created and verified |
| Remote bind policy (live) | `nico remote status`, `nico remote check --host …` | Tailscale reported "not installed"; wildcard and LAN-without-opt-in refused (exit 1); loopback and a tailnet address allowed |
| Device tokens (live) | `nico remote devices issue/revoke` + mobile API | device token authenticated status and a real Ollama chat; after revoke → 401 `bad-device`; pairing code still → 200 |
| Encrypted backup (live) | `nico backup create/inspect/verify/restore` | AES-256-GCM archive of 7 state files verified and restored into a fresh home; restored pairing accepted the original code; DPAPI archive restored the same way |
| Backup refusal paths (live) | wrong passphrase, flipped ciphertext byte, second restore | `InvalidTag` reported for both tampering cases (exit 1); overwrite refused with the `--force` hint |
| Credential refusal | `tests/nico/test_memory.py` (6 secret kinds) | API, `memory_manage` tool and automatic extractor all refuse to store them |
| Audio devices (live) | `nico voice --devices` (temp home, `[nico] enabled`) | 16 microphones / 21 speakers enumerated from PortAudio, defaults marked |
| Speech health (live) | `nico health` | `[ok] speech: faster-whisper + kokoro (af_heart), 16 input / 21 output device(s)` — 10 ok, 0 skipped |
| Microphone capture (live) | `record_until_silence(max_seconds=3, startup_silence_seconds=1)` | real 16 kHz WAV, 15,360 frames / 0.96 s (RMS 0.5 → silence, as expected with no speech) |
| Local TTS (live) | Kokoro `af_heart`, 5-word sentence | 241,244-byte 24 kHz WAV, 5.03 s |
| STT round-trip (live) | faster-whisper `base` transcribing that WAV | `"Nico voice check the quick brown fox jumps over the lazy dog"` |
| Wake-word gate on real audio (live) | synth → transcribe → `WakeWordMatcher` | `"turn on the lights"` → not addressed; `"Nico, what time is it?"` → command `"what time is it?"` |
| Voice turn (live) | `VoiceLoop.prepare()` + `_answer(...)` with `qwen2.5:3b` | `I am NICO, running locally on your own computer.` printed **and spoken**; audit row `tool=text_to_speech agent=nico.voice risk=low` |
| Spoken output denial (live) | `auto_approve_max_risk = "read-only"`, then `speak()` | `Voice output blocked: the permission gateway did not approve text_to_speech.` + pending approval, no audio |
| Push-to-talk without a TTY (live) | `nico voice --push-to-talk` | exit 1, "Push-to-talk needs an interactive terminal on stdin" |
| Model discovery and fit (live) | `nico model status --json` | qwen2.5:3b: 1.8 GB installed, needs 3.6 GB / 9.4 GB available on CPU, fits; gemma4:12b: 7.0 GB, needs 9.6 GB / 9.4 GB, does **not** fit |
| Gated model switch (live) | `nico model use qwen2.5:3b` | blocked as `medium` with pending approval; after `permissions approve`, active model set and both defaults persisted |
| Gated model pull (live) | `nico model pull qwen2.5:0.5b` | blocked as `high`; request denied; no download or model listed |
| Model unload (live) | `nico model unload gemma4:12b` | unloaded; `/api/ps` returned an empty model list |
| Oversized model refused through the CLI (live) | `nico ask -a orchestrator -m gemma4:12b …` | exit 1, `Model error: … does not fit … 9.6 GB … 9.4 GB …`; no inference |
| Multi-step orchestration (live) | `nico ask -a orchestrator --tools calculator "…17*23…+19…"` | `calculator` twice: `391.0`, `410.0`; final answer 410; `turns: 2` |
| Model lifecycle health (live) | `nico health --json` | 11 ok, 0 warn, 0 fail, 0 skipped; `model_lifecycle: ok` |
| Windows host/screen info (live) | `nico desktop info --json` | Windows 10.0.26200, AMD64, 8 CPUs, one 1536×864 monitor, 235.84 GB free |
| Visible windows (live) | `nico desktop windows --json` | 4 real windows: Settings, Freebuff, Microsoft Edge and SystemSettings |
| Screen awareness off (live) | `nico desktop screen` | exit 1, "Screen awareness is off", no capture |
| Screen capture (live) | enable `screen_awareness`, `nico desktop screen` | medium pending request; after approval, 164,532-byte PNG, 1536×864 |
| `ask --screen` policy (live) | `nico ask --screen` | awareness off → clean refusal; awareness on → separate `nico.ask` medium pending request, no capture |
| Desktop executable refusal (live) | approve a user-space `.exe`, then `nico desktop open <exe>` | medium approval consumed; tool refused executable suffix |
| Protected path escalation (live) | `nico desktop open C:\Windows\System32\notepad.exe` | classified critical because `C:\Windows` is protected |
| Desktop health (live) | `nico health --json --no-network` | 9 ok, 0 warn, 0 fail, 2 skipped; `desktop: ok` |
| Browser install (live) | `python -m playwright install chromium` | Chromium `158.0.8127.18` downloaded; headless launch succeeded |
| Real browser navigation (live) | `BrowserNavigateTool` → `https://example.com` | success, HTTP 200, `Title: Example Domain` |
| Private form action (live) | form action `http://127.0.0.1:9/steal`, click | refused: `SSRF blocked: URL resolves to private IP: 127.0.0.1` |
| Private subresource (live) | page loads `http://127.0.0.1:9/private.png` | request aborted and recorded by `BrowserGuard` |
| Form-field guards (live) | password and file inputs | password refused without `allow_secret`; file upload refused |
| Download guard (live) | click a `data:` download link | download cancelled and recorded (`blocked_download_count: 1`) |
| Browser screenshot (live) | navigate `https://example.com`, `BrowserScreenshotTool(path=…)` | success, 35,482-byte PNG written to the temp directory |
| Citation research (live) | `nico web research "Python 3.13 release notes" --max-results 3` | report with three numbered sources and matching source list |
| Google CLI surface (live) | `nico google --help` | gmail/calendar/drive/tasks groups registered |
| Google not-connected path (live) | `nico google gmail search "is:unread"` | exit 1, "gmail is not connected. Run `nico connect gmail` first." |
| Google gateway denial (offline) | `tests/nico/test_google.py::test_medium_archive_is_denied_before_the_tool_body_runs` | pending medium approval, connector archive list remains empty |
| Google approval + replay (offline) | `test_approved_archive_executes_once` | one archive after approval, replay denied |
| Google output fencing (offline) | `test_google_tool_output_is_external_and_injection_fenced` | `[UNTRUSTED EXTERNAL CONTENT]`, `injection_flagged=high` |
| GitHub CLI surface (live) | `nico github --help` | repo/issue/pr/commit groups registered |
| GitHub not-connected path (live) | `nico github repo list` | exit 1, "github is not connected. Run `nico connect github` first." |
| GitHub comment denial (offline) | `tests/nico/test_github.py::test_medium_comment_is_denied_before_the_body_runs` | pending medium approval, connector comment list remains empty |
| GitHub approval + replay (offline) | `test_approved_merge_executes_once` | one merge after approval, replay denied |
| GitHub output fencing (offline) | `test_github_output_is_external_and_injection_fenced` | `[UNTRUSTED EXTERNAL CONTENT]`, `injection_flagged=high` |
| WhatsApp CLI surface (live) | `nico whatsapp --help` | status/contacts/send groups registered |
| WhatsApp disabled state (live) | `nico whatsapp status` | disabled, 0 allow-listed contacts, default account not connected |
| WhatsApp send approval (live) | `nico whatsapp send …` | exit 1, high-risk approval pending, no bridge opened |
| WhatsApp second-layer refusal (live) | approve the pending request, retry the send | approval consumed; `WhatsApp is not enabled`; no message sent |
| WhatsApp bridge build (live) | `npx tsc --noEmit`, `npm run build` | both exit 0 |
| WhatsApp QR handshake (live) | `node dist/bridge.js` + `WhatsAppBaileysChannel` | real `{"type":"qr"}` event, QR received by the Python channel, clean disconnect |
| Home Assistant CLI surface (live) | `nico home --help` | setup/status/control/lock groups registered |
| Home Assistant disconnected state (live) | `nico home status` | exit 1, `Run \`nico home setup\` first`; no request |
| Home Assistant control approval (live) | `nico home control light.kitchen turn_on` | exit 1, medium approval pending (`approval 931a125db024`) |
| Home Assistant second-layer refusal (live) | approve that request, retry | approval consumed; `home_assistant is not connected`; exit 1 |
| Shopping CLI surface (live) | `nico shop --help`, `nico shop search "coffee grinder"` | groups registered; search exits 1 with the exact credential keys needed |
| Shopping/HA offline acceptance | connector + NICO tests with mocked HTTP | 68 passed (53 NICO + 15 connector) |
| Autonomy CLI surface (live) | `nico autonomy --help`, `add --help` | add/status/tick/inbox/flush/start registered |
| Scheduled autonomy run (live) | `nico autonomy add "Reply with exactly: autonomy ready" … --tools think` → `nico autonomy tick` (Ollama `qwen2.5:3b`) | task completed, reply "autonomy ready", run logged, notification delivered |
| Autonomy tier refusal (live) | task declaring `home_assistant_lock`, then `nico autonomy tick` | paused unexecuted, exit 1, no inference; `status` lists the reason |
| Crash recovery (live) | first tick interrupted by a dict-result bug, then `tick` | `Recovered 1 interrupted task(s)`; the retry completed |
| Overnight notification hold (live) | quiet hours `00:00–23:59`, real run, `inbox`, `flush` | held until 23:59 (`inbox` shows `held`), `flush` delivered 1 |

## 3. Files created / modified

Created:

- `src/openjarvis/nico/__init__.py`, `identity.py`, `profile.py`, `health.py`,
  `cli.py`, `memory.py`, `voice.py`, `voice_session.py`, `models.py`,
  `desktop.py`, `research.py`
- `src/openjarvis/tools/desktop.py`, `src/openjarvis/cli/desktop_cmd.py`
- `src/openjarvis/nico/google.py`, `src/openjarvis/tools/google.py`,
  `src/openjarvis/cli/google_cmd.py`
- `src/openjarvis/connectors/github.py`, `src/openjarvis/nico/github.py`,
  `src/openjarvis/tools/github.py`, `src/openjarvis/cli/github_cmd.py`
- `src/openjarvis/nico/whatsapp.py`, `src/openjarvis/tools/whatsapp.py`,
  `src/openjarvis/cli/whatsapp_cmd.py`
- `src/openjarvis/connectors/home_assistant.py`,
  `src/openjarvis/nico/home_assistant.py`,
  `src/openjarvis/tools/home_assistant.py`, `src/openjarvis/cli/home_cmd.py`
- `src/openjarvis/connectors/shopping.py`, `src/openjarvis/nico/shopping.py`,
  `src/openjarvis/tools/shopping.py`, `src/openjarvis/cli/shop_cmd.py`
- `src/openjarvis/nico/autonomy.py`, `src/openjarvis/nico/scheduler.py`,
  `src/openjarvis/cli/autonomy_cmd.py`, `tests/nico/test_autonomy.py`
- `src/openjarvis/security/permission_gateway.py`, `security/memory_privacy.py`,
  `security/browser_guard.py`
- `src/openjarvis/cli/web_cmd.py`
- `tests/nico/conftest.py`, `test_gateway.py`, `test_gateway_bypass.py`,
  `test_identity.py`, `test_config.py`, `test_health_cli.py`, `test_memory.py`,
  `test_voice.py`, `test_models.py`, `test_desktop.py`, `test_browser_guard.py`,
  `test_research.py`
- `tests/nico/test_google.py`, `tests/connectors/test_google_operations.py`
- `tests/nico/test_github.py`, `tests/connectors/test_github.py`
- `tests/nico/test_whatsapp.py`
- `tests/nico/test_home_assistant.py`, `tests/nico/test_shopping.py`,
  `tests/connectors/test_home_assistant.py`, `tests/connectors/test_shopping.py`
- `docs/NICO_BASELINE_AUDIT.md`, `NICO_ARCHITECTURE.md`, `NICO_FEATURE_MATRIX.md`,
  `NICO_IMPLEMENTATION_ROADMAP.md`, `NICO_TEST_STRATEGY.md`, this report

Modified (additive, no behaviour change unless `[nico]` is enabled):

- `src/openjarvis/core/config.py` — `NicoConfig`, `nico` section parsing, profile hook in `load_config`
- `src/openjarvis/tools/_stubs.py` — `action_gateway` parameter, gateway gate, approval satisfies the legacy confirmation flag
- `src/openjarvis/cli/__init__.py` — identity-aware help/version, `health`/`about`/`permissions` registration, `main(prog_name=…)`
- `src/openjarvis/cli/_banner.py` — NICO banner when the identity is active
- `src/openjarvis/memory/store.py` — `Fact.kind/scope/updated_at`, `add_entry/update/remove`
- `src/openjarvis/memory/service.py` — extracted facts containing credentials are dropped
- `src/openjarvis/tools/memory_manage.py` — credential-bearing writes are refused
- `src/openjarvis/cli/memory_cmd.py` — `personal`, `recall`, `export`, `import`, `backup`, `restore`
- `pyproject.toml` — `nico = "openjarvis.nico.cli:main"` console script
- `src/openjarvis/cli/_voice_chat.py` — wake-word gating for recorded speech, gateway authorization before speaking, local-only TTS allow-list
- `src/openjarvis/cli/chat_cmd.py` — `--wake-word/--no-wake-word`, wake-word notice in the banner
- `src/openjarvis/speech/_tts_discovery.py` — `[nico]` voice preference and an `allowed` fallback filter
- `src/openjarvis/nico/health.py` — speech check reports installed backends and real device counts
- `src/openjarvis/cli/__init__.py` — `voice` command registration
- `src/openjarvis/agents/_stubs.py` — `_ensure_nico_model()` lifecycle hook (no-op outside NICO)
- `src/openjarvis/agents/orchestrator.py`, `native_react.py` — call the hook before their loops
- `src/openjarvis/cli/model.py` — gated pull, `model status/use/unload`, fit reporting
- `src/openjarvis/cli/ask.py` — clean `NicoModelError` message instead of a traceback
- `src/openjarvis/nico/health.py` — `model_lifecycle` health check
- `src/openjarvis/security/permission_gateway.py` — `model_pull` high, `model_switch` medium, `model_unload` low; desktop tiers and Windows destructive/protected patterns
- `src/openjarvis/security/capabilities.py` — `desktop:read`, `desktop:control`, `screen:capture` canonical capabilities
- `src/openjarvis/security/data_boundary_audit.py` — desktop tools classified as local-access surfaces
- `src/openjarvis/cli/_screen.py` — capture destination passed by environment variable, optional output path
- `src/openjarvis/cli/ask.py` — `--screen` routed through `capture_for_ask()` and the NICO screen policy
- `src/openjarvis/nico/health.py` — `desktop` health check with PowerShell availability
- `src/openjarvis/tools/browser.py` — request/redirect/download/form guards, guarded screenshot destinations
- `src/openjarvis/security/permission_gateway.py` — `browser_screenshot` is medium (it writes a file)
- `src/openjarvis/cli/__init__.py` — `web` command registration
- `src/openjarvis/security/__init__.py` — lazy `BrowserGuard`/`NicoBrowserError` exports
- `src/openjarvis/connectors/gmail.py` — bounded `search_messages`
- `src/openjarvis/connectors/gcalendar.py` — bounded event listing/search and shared event-document shaping
- `src/openjarvis/connectors/gdrive.py` — Drive search, text export/download and binary refusal
- `src/openjarvis/connectors/google_tasks.py` — bounded task listing with completed filtering
- `src/openjarvis/security/permission_gateway.py` — Google read/write risk tiers
- `src/openjarvis/security/capabilities.py` — canonical `network:fetch` floor for Google tools
- `src/openjarvis/security/data_boundary_audit.py` — all nine Google tools are connector-network surfaces
- `src/openjarvis/cli/__init__.py`, `src/openjarvis/tools/__init__.py` — Google CLI/tool registration
- `src/openjarvis/connectors/__init__.py` — GitHub connector registration
- `src/openjarvis/server/connectors_router.py` — GitHub token validation route
- `src/openjarvis/security/permission_gateway.py` — GitHub read/write risk tiers
- `src/openjarvis/security/capabilities.py` — canonical `network:fetch` floor for GitHub tools
- `src/openjarvis/security/data_boundary_audit.py` — all fifteen GitHub tools are connector-network surfaces; WhatsApp send/status boundary classes
- `src/openjarvis/core/config.py` — `[nico]` WhatsApp fields and `[[nico.whatsapp_accounts]]` parsing
- `src/openjarvis/channels/whatsapp_baileys.py` — Windows `npm.cmd` resolution
- `src/openjarvis/channels/whatsapp_baileys_bridge/src/bridge.ts` — silent Baileys logger, bounded reconnect backoff, Baileys rc14
- `src/openjarvis/cli/__init__.py`, `src/openjarvis/tools/__init__.py`, `src/openjarvis/security/permission_gateway.py`, `src/openjarvis/security/capabilities.py` — WhatsApp CLI/tool/risk/capability registration
- `src/openjarvis/core/credentials.py` — `home_assistant` and `shopping` credential groups
- `src/openjarvis/connectors/__init__.py` — Home Assistant and shopping auto-registration
- `src/openjarvis/security/permission_gateway.py`, `src/openjarvis/security/capabilities.py`, `src/openjarvis/security/data_boundary_audit.py` — Home Assistant/shopping risk, capability and boundary registration
- `src/openjarvis/scheduler/store.py` — additive `deferred_notifications` table and accessors (existing tables unchanged)
- `src/openjarvis/core/config.py` — `quiet_hours_enabled`, `quiet_hours_start`, `quiet_hours_end`, `timezone`
- `src/openjarvis/nico/profile.py` — quiet-hours and timezone validation at profile load
- `src/openjarvis/cli/__init__.py` — `autonomy` group registration

## 4. Defects found and fixed during implementation

| Defect | How it was found | Fix |
|---|---|---|
| Approved actions were still refused by the legacy `requires_confirmation` boolean on non-interactive executors, making approvals unusable | real `shell_exec` gate smoke test (step 3 failed) | a gateway-issued single-use approval now satisfies that boolean; without a gateway the old refusal is unchanged (covered by two tests) |
| `nico memory personal` showed nothing for memories written through the API, because the CLI used `local-user` while the writer used another id | live CLI smoke run | added `[nico] user_id`; every entry point now resolves the same personal scope (config + test) |
| Backup manifests reported only the viewer's visible entries although the file contains every user's records | live backup smoke run | manifest now reports the store-wide count |
| `load_config` referenced an undefined `logger` in the new hook | `ruff` (`F821`) | local logger use |
| Retrying a blocked action accumulated duplicate pending approvals | design review | creating a request expires the previous pending one for the same intent (tested) |
| `LOCAL_ENGINES` listed `llama_cpp` but the engine registry registers `llamacpp`, so a fully local llama.cpp install was refused as a cloud provider and `nico` could not load the config at all | `nico voice --devices` on this machine (config detected `llamacpp`) | added the real registry key (legacy alias kept) + `test_llamacpp_registry_key_counts_as_local` |
| A refused NICO configuration surfaced as a Python traceback instead of a message | same live run | `nico` CLI converts `NicoConfigurationError` into a Click/system message + `test_cli_reports_a_refused_config_as_a_message` |
| The autonomy scheduler re-acquired a non-reentrant `Lock` from `_advance`, which would deadlock on the first run | code review before the tests | `_advance` now assumes the caller holds the lock; every execution test exercises the path |
| An agent result is a dict, but run logs are TEXT, so the first live autonomy tick aborted after the model call and left the task `running` | live `nico autonomy tick` against Ollama | results are JSON-serialised before logging (`test_structured_results_are_logged_as_json`); the stuck task was then recovered by the next tick, live |
| Installing torch for local TTS made `import openjarvis.cli` load numpy, because the storage package imports optional backends to register them and `colbert_backend` imported torch before checking for `colbert-ai` | regression suite: `test_importing_cli_does_not_import_numpy` failed (it passes on the unmodified tree) | `colbert_backend` now checks for the `colbert-ai` package before importing torch; `import openjarvis.cli` is numpy- and torch-free again and the test passes |
| The model guard could not see Ollama's exact model size because `ask` wraps the engine in `GuardrailsEngine` (`_engine`) and `InstrumentedEngine` (`_inner`); a 12B model was underestimated and loaded | live oversized-model run loaded `gemma4:12b` instead of refusing it | lifecycle unwraps both decorator layers before reading `/api/tags`, and a regression test covers a decorated engine; the same CLI command now refuses with exit 1 and no inference |
| Screen-capture output was interpolated into a PowerShell command string, so a crafted output path could inject PowerShell | security review of the existing `_screen.py` while adding the desktop layer | destination is passed through `NICO_CAPTURE_PATH`; the script is fixed and the path never becomes command text |
| The four new desktop tools had no data-boundary classification, so the regression suite failed its audit invariant | full regression run: 62 failures instead of 61 | all four were added to `LOCAL_ACCESS_TOOLS`; the audit's 201 tests pass |
| `desktop screen` errors lost the literal `[nico]` tag when printed through Rich | live awareness-off run showed `Set  screen_awareness` | messages now say `nico.screen_awareness`, which is unambiguous and markup-safe |
| An empty `desktop_open` path resolved to the current directory and could open it | code review before live validation | empty paths are rejected before path resolution |
| `browser_screenshot` was classified read-only even though it writes a caller-supplied file | Phase 7 security review | it is now medium risk, enforces `allowed_dirs`, sensitive-file names and protected directories, and validates the destination before taking the screenshot |
| Browser SSRF only checked the initial navigation URL, so a redirect, iframe, image or form action could reach a private address | Phase 7 security review | a `BrowserGuard` routes every request through the same SSRF policy and validates the final URL |
| `nico install uninstall --purge` crashed with `WinError 32` on `approvals_gateway.db`: the installer called `load_config()`, which installs the permission gateway and opens the database it was about to delete | live purge run in a temporary root | the installer reads the few profile defaults from TOML instead, `release_state_handles()` closes any gateway/audit handle before deletion, and a failed delete is reported as `blocked` (`test_purge_reports_a_blocked_delete`, `test_installer_defaults_do_not_open_a_gateway`) |
| `deploy/windows/nico-install.ps1` failed to parse: PowerShell 5.1 reads a BOM-less file as ANSI, and the em dashes became smart quotes that terminated strings early | live `-DryRun` invocation | the script is ASCII-only (`grep '[^ -~]'` is clean); the same run then completed |

## 5. Security findings and posture

Implemented and adversarially tested:

- five-tier risk model with deterministic classification (no model in the loop);
- destructive-command and protected-path escalation to `critical`;
- explicit approval for `medium`+ (default `auto_approve_max_risk = "low"`);
- persisted approvals with TTL, single use, argument+agent binding;
- `critical` requires the out-of-band confirmation code — an interactive "yes"
  is never enough;
- durable revocation scopes for tools and agents;
- fail-closed on store, classifier, audit or approver failure;
- every decision written to the existing Merkle-chained audit log;
- credentials are refused in memory on every write path (memory API, agent
  `memory_manage` tool, automatic extractor) by a deterministic detector that
  never echoes the matched value into logs or errors;
- universal enforcement through `ToolExecutor`, including lazily created
  executors and the direct-operation helper;
- Windows desktop actions are narrow: read-only inspection, opt-in screen
  capture, allow-listed document opens, executable/script refusal, sensitive
  file refusal, and `security.allowed_dirs` enforcement;
- Windows destructive commands and writes to `~/.openjarvis` escalate to
  critical, and screen capture no longer interpolates a path into PowerShell;
- browser navigation is limited to HTTP(S), refuses embedded credentials and
  private/metadata destinations, and checks redirects, iframes, subresources
  and form actions; downloads are cancelled, password/file fields are guarded
  and screenshot destinations obey the file policy;
- non-local browser/search output still passes through the real prompt-injection
  scanner and is fenced before it reaches a model;
- Google reads are bounded and read-only; Gmail archive/Calendar RSVP are
  medium, Gmail trash is high, and all three writes require explicit
  confirmation. Google tool output is non-local and injection-fenced. No email
  send or Drive-write operation exists;
- local-only mode refuses cloud engines loudly instead of falling back.

Residual risks (accepted for now, must be closed before release):

1. In-process Python can always call `tool.execute()` directly if code chooses
   to bypass `ToolExecutor`; the gateway guards the dispatch boundary, not the
   object. Spoken output has the same shape: it is gated by asking the gateway
   for `text_to_speech`, but a caller could synthesize directly through the TTS
   backend, bypassing that request. Sandboxing/process isolation remains open:
   Phase 14 delivered remote policy, device tokens and encrypted backups, not a
   process sandbox. Phase 6 constrains the exposed desktop operations but does
   not turn the Python process into a security boundary.
2. Approvals can be decided from a paired phone: the mobile web app and the
   WhatsApp bridge both list pending gateway requests and record decisions.
   Both require the pairing code or an allow-listed contact, the confirmation
   code is never exposed to them, and critical actions still need it. Delivery
   of *notifications* remains local (no push to a phone), and a model turn whose
   tool needs approval reports the approval instead of blocking the turn.
3. Without the PyO3 extension the capability backend runs its Python fallback;
   behaviour is equivalent but not native-accelerated.
4. The audit DB path defaults to the user profile. Encrypted backups exist
   (Phase 14), but DPAPI archives only open for the same Windows user on the
   same machine, and state on disk is protected by the archive rather than
   encrypted at rest.
5. The RAM/VRAM guard is a conservative estimate, not a measurement of every
   quantization. It uses exact installed size when Ollama reports it and says
   when memory could not be detected; it can be disabled explicitly. On this
   host it correctly refused a 12B model that Ollama would have run on CPU.
6. Browser downloads are blocked unconditionally. That is safe but not a
   complete download workflow; an approved save-to-allowed-directory flow is
   future work. Browser cookies/profiles are not persisted, so authenticated
   browsing and CAPTCHA/login flows were not exercised.
7. Google Workspace has no live acceptance evidence: OAuth consent, real API
   reads and the approved Gmail/Calendar writes were not run against Google.
   The tools, risk tiers, denial/approval flow and injection fencing are
   verified offline against mocked connector APIs.

## 6. External acceptance dependencies (not tested)

| Dependency | Blocks |
|---|---|
| Google account + OAuth consent | live Gmail, Calendar, Drive and Tasks acceptance (Phase 8 implementation and offline tests are complete) |
| Dedicated GitHub repository | GitHub workflows (Phase 9) |
| Two WhatsApp accounts | WhatsApp integration (Phase 10) |
| A phone linked to WhatsApp (QR scan) | live Baileys login and message send/receive for the mobile chat bridge (its policy, model turn and reply path are verified with a stub channel) |
| Home Assistant instance; Amazon/Flipkart accounts | live Phase 11 reads/control and catalogue search (implementation and offline tests are complete) |
| A human speaking a wake-word request (audio hardware and the speech extras are installed and verified; only a live human utterance and barge-in remain) | voice acceptance beyond the synthesized round-trip |
| Rust toolchain | PyO3 native build, Tauri desktop |
| iOS/Android toolchains | native mobile clients (Phase 13) |
| Tailscale account/network | live tailnet bind and a phone-over-Tailscale request (policy, detection and refusal are tested; Tailscale is not installed here) |
| A second Windows user or machine | restoring a DPAPI backup outside the account that created it (the passphrase/AES path is portable and verified) |
| A clean second machine | clean-install acceptance (Phase 15); the bootstrap has only run with `-DryRun` here |
| A real sign-out/sign-in | the per-user logon task is registered by the user and starts `nico serve` at logon; nothing was registered on this host |

## 7. How to install and run what exists today

```powershell
cd C:\Users\yatin\Pictures\OpenJarvis-main
uv sync --extra dev                 # creates .venv (Python 3.11)
uv sync --extra speech --extra voice # local faster-whisper STT + Kokoro TTS
# optional: enable NICO permanently
copy configs\openjarvis\examples\nico.toml "$env:USERPROFILE\.openjarvis\config.toml"
uv run nico install status            # prerequisites, paths, task; exit 1 if not ready
uv run nico install apply --dry-run   # show what would be written/registered
uv run nico install apply --yes       # config + `nico` shim (add --service/--startup/--pull)
uv run nico install uninstall --yes   # remove shim/task/startup, keep state
uv run nico install uninstall --yes --purge   # also delete NICO state (safety-checked)
uv run nico install update            # checkout revision + the pull/resync steps
powershell -ExecutionPolicy Bypass -File deploy\windows\nico-install.ps1 -DryRun
uv run nico about              # identity
uv run nico health             # checks config, Ollama, model, gateway, audit, storage
uv run nico ask "hello"        # local inference via Ollama
uv run nico permissions pending
uv run nico permissions approve <id> [--code <code>]
uv run nico autonomy status              # tier, quiet hours, paused work
uv run nico autonomy add "morning brief" --type cron --value "0 7 * * *" --tools think
uv run nico autonomy tick                # run due tasks once (recovers crashes)
uv run nico autonomy inbox               # held notifications
uv run nico autonomy flush               # release held notifications
uv run nico autonomy start               # foreground autonomy daemon
uv run nico permissions revoke tool:shell_exec
uv run nico voice --devices          # real microphones and speakers
uv run nico voice                    # wake-word hands-free session ("nico, …")
uv run nico voice --push-to-talk     # Ctrl+Alt+N starts each request
uv run nico model status             # installed models + RAM/VRAM fit
uv run nico model use qwen2.5:3b     # gated switch, persisted
uv run nico model pull qwen2.5:0.5b  # gated download (fit + high-risk approval)
uv run nico model unload             # release the active loaded model
uv run nico desktop info              # read-only Windows host/screen info
uv run nico desktop windows           # visible windows (read-only)
uv run nico desktop screen            # requires screen_awareness and approval
uv run nico desktop open <path>       # safe document/folder open, approval
uv sync --extra browser                # Playwright package
python -m playwright install chromium  # browser binary
uv run nico web search "query"         # gated search results
uv run nico web fetch https://example.com
uv run nico web research "query" --max-results 5
uv run nico connect gmail                # shared Google OAuth; also gcalendar/gdrive/google_tasks
uv run nico google gmail search "is:unread"
uv run nico google calendar upcoming --days 7
uv run nico google drive search "quarterly report"
uv run nico google tasks list
uv run nico home setup --url http://homeassistant.local:8123
uv run nico home status --domain light
uv run nico home control light.kitchen turn_on --data '{"brightness": 120}'
uv run nico shop search "coffee grinder"
uv run nico mobile pair                  # one-time code for a phone (digest only)
uv run nico mobile status                # pairing, threads, pending approvals
uv run nico mobile web                   # http://127.0.0.1:8787/m/ (loopback)
uv run nico mobile web --allow-network   # reachable on the LAN; code still required
uv run nico mobile whatsapp              # answer allow-listed WhatsApp messages
uv run nico remote status                # Tailscale, addresses, device tokens
uv run nico remote check --host 0.0.0.0  # explains a refusal without binding
uv run nico remote devices issue "Pixel 9"
uv run nico remote devices revoke <device-id>
uv run nico mobile web --tailscale       # tailnet-only bind (needs Tailscale)
uv run nico backup create --out nico.nico-backup --passphrase-file pass.txt
uv run nico backup inspect nico.nico-backup
uv run nico backup verify nico.nico-backup --passphrase-file pass.txt
uv run nico backup restore nico.nico-backup --passphrase-file pass.txt --home <dir>
```

To enable NICO permanently, add to `%USERPROFILE%\.openjarvis\config.toml`:

```toml
[nico]
enabled = true
auto_approve_max_risk = "low"   # read-only | low | medium | high | critical
approval_ttl_seconds = 900
local_only = true
default_model = "qwen2.5:3b"    # qwen3.5:4b when it is installed
model_memory_guard = true       # refuse a model that does not fit
model_disk_reserve_gb = 2.0
user_id = "yatin"               # personal memory scope
memory_privacy_enabled = true   # refuse credentials in any memory write
voice = "af_heart"              # Kokoro voice
voice_backend = "kokoro"        # local backend while local_only = true
wake_word = "nico"
wake_word_required = true
push_to_talk_hotkey = "ctrl+alt+n"
screen_awareness = false          # opt in before `desktop screen`/`ask --screen`
mobile_enabled = true             # `nico mobile web` / `whatsapp` need this
mobile_allow_approvals = true     # decide approvals from the phone; critical needs the code
mobile_max_history = 20           # messages replayed for one mobile thread
```

Memory commands:

```powershell
uv run nico memory personal                 # scoped facts/preferences/projects/summaries
uv run nico memory recall "coffee"          # ranked recall
uv run nico memory export memories.json
uv run nico memory backup memories.jsonl    # writes a sha256 manifest next to it
uv run nico memory restore memories.jsonl   # refuses tampered backups
```

Without `[nico]`, `jarvis` behaves exactly as before.

## 8. Remaining work (in order)

No planned phase is unimplemented. What remains is verification this host cannot
provide, plus the release steps that depend on it.

1. **Clean machine.** On a fresh Windows profile run
   `deploy/windows/nico-install.ps1`, then `nico install status` and one chat
   turn. This is the only way to prove the bootstrap end to end; here it ran
   only with `-DryRun`.
2. **Logon task.** Register it with `nico install apply --yes --service`, sign
   out and back in, and confirm `nico serve` starts and answers on
   `127.0.0.1:8787`. Nothing was registered on this host: it changes what runs
   at sign-in, so it stays a user action. The command itself is unit-tested.
3. **Live accounts.** Google OAuth, a GitHub test repository, two WhatsApp
   accounts with a QR link, and a Home Assistant instance. Shopping and Home
   Assistant are implemented but were not exercised against live services; no
   cart or purchase action exists.
4. **Transport and clients.** A Tailscale tailnet with `nico mobile web
   --tailscale` from a phone, then native iOS/Android clients (needs Xcode,
   Android SDK and Rust).
5. **Hardening and measurement.** A process sandbox, encryption at rest for
   live state, performance numbers and a multi-day soak.

Details and dependencies: `NICO_IMPLEMENTATION_ROADMAP.md`. Phase 5's remaining
local gaps are listed in §1 and the roadmap: a real large-model download,
adaptive per-task routing, live native-ReAct multi-step reliability on a 3B
model, and rollback. Phase 7's remaining gaps are uploads, CAPTCHA/login and
persistent browser profiles, an approved-download flow, model-synthesized
research prose, and a live GUI screenshot acceptance run.

Release readiness requires closing §5 residual risks 1–4 and every row in §6,
then re-running the full workflow list with recorded evidence.
