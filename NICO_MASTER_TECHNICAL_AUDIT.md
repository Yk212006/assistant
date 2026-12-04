# NICO Master Technical Audit

**Document:** `NICO_MASTER_TECHNICAL_AUDIT.md`
**Project:** NICO (product identity over the OpenJarvis foundation)
**Repository:** `C:\Users\yatin\Pictures\OpenJarvis-main` (git branch `feature/nico-complete-remediation`)
**Audit date:** 2026-12-02 (audit performed against the working tree as of this date)
**Audit type:** Read-only. No files, dependencies, configuration, tests or runtime state were modified.
**Prepared for:** Establishing the official baseline for all future NICO development.

---

## Table of contents

1. Executive summary
2. Complete project architecture
3. Feature inventory
4. Feature status matrix
5. AI and model infrastructure audit
6. Voice system audit
7. WhatsApp integration audit
8. Browser and web integration audit
9. Desktop and operating system integration audit
10. Server and remote access audit
11. UI and UX audit
12. Testing and code quality report
13. Performance and resource optimization
14. Security and privacy assessment
15. Installation and deployment assessment
16. Dependency map
17. Bugs and technical debt
18. Missing functionality
19. Completion percentage
20. Prioritized master roadmap
21. Recommended immediate next steps
22. Verification and process report

---

## 1. Executive summary

NICO is not a second application. It is a product identity and policy layer built on top of the existing OpenJarvis foundation (`src/openjarvis/`). The foundation supplies agents, tools, engines, memory, security, scheduling, connectors and speech; NICO (`src/openjarvis/nico/`) supplies branding, a local-first configuration profile, a universal five-tier permission gateway, scoped memory, voice policy, model lifecycle, Windows desktop control, browser/research guards, mobile access, remote access, backup and installer integration. No second orchestration engine, tool registry, memory backend or configuration format was introduced.

### 1.1 What is actually true of this checkout

- The NICO layer is real and large: **37 modules / ~18,095 lines** under `src/openjarvis/nico/`, plus NICO-aware edits to `security/`, `tools/`, `cli/`, `core/`.
- Automated verification of the NICO subset is strong: **1,263 NICO tests collected**, with the most recent full audited run reporting **5,963 passed, 126 skipped, 5 deselected, 0 failed** across the nine audited suites (`tests/nico`, `tests/security`, `tests/channels`, `tests/scheduler`, `tests/tools`, `tests/cli`, `tests/memory`, `tests/connectors`, `tests/install`) on 2026-11-22.
- `ruff check src/ tests/` and `ruff format --check src/ tests/` are clean (1,584 files formatted).
- Several capabilities were proven live on this Windows host: local Ollama inference (`qwen2.5:3b`), semantic memory recall (384-d MiniLM), a real Windows global hotkey (`RegisterHotKey` + `WM_HOTKEY`), desktop keyboard/mouse/clipboard, crash recovery (killed daemon restarted in ~20 s), the mobile PWA backend over real HTTP, a TLS `/healthz` round trip, provider repair and task planning decomposition.
- **This installation is not "installed".** `nico install status` reports `ready: no`: no `[nico]` section enabled in `config.toml`, no `nico` shim, no logon task, no Startup entry, watchdog not running. The code exists and is tested; this host runs from a source checkout with a hand-made config.
- **The rest of the repository does not pass on Windows.** The non-NICO suite reports roughly **121 failed, 9,798 passed, 306 skipped** on this host (CI marker filter, 6 workers): an unbuilt Rust extension, POSIX assumptions and stale expectations. None of the failures is in code the NICO branch touched.
- The Rust extension (`openjarvis_rust`) **is** now built on this host (Rust 1.89.0 + MSVC 14.44.35207 + Windows SDK 10.0.26100) and `RUST_AVAILABLE` is `True` in `.venv`. It is a local `.venv` backend only; it is not packaged for end users.
- Live verification is blocked for anything needing an external account, hardware, a phone, a microphone, a reboot/soak window or a linked WhatsApp account.

### 1.2 Headline numbers

| Metric | Value |
|---|---|
| Python modules in `src/openjarvis/` | 771 |
| NICO modules | 37 |
| Registered tools (measured) | 140 |
| Registered agents | 22 |
| Top-level CLI commands | 66 |
| NICO tests collected | 1,263 |
| Nine audited suites (latest measured) | 5,963 passed / 126 skipped / 5 deselected / 0 failed |
| `tests/core` | 328 passed / 2 skipped / 0 failed |
| `tests/memory` | 260 passed / 9 skipped |
| Test files in repo | 803 |
| Test cases collected (all) | ~11,161 |
| Runtime dependencies | 22 required, 57 optional extras |
| Python requirement | `>=3.11,<3.14` |
| `nico health` on this host | 12 ok / 0 warn / 0 fail / 0 skipped (last measured) |
| `nico install status` | `ready: no` |

### 1.3 Critical risks (summary)

1. **Not installed / not supervised on this host** — no boot-time start, no crash recovery watchdog running, no shim.
2. **Identity/enablement disagreement** — `nico install status` reads `[nico] disabled` while `nico health` reports "NICO profile enabled". A shared `effective_enabled`/`profile_state` predicate was introduced to fix this; still to be verified on a clean install.
3. **Native extension not packaged for end users** — Rust extension builds locally only; consumers must degrade explicitly.
4. **Non-NICO suite red on Windows** — ~121 failures hide real regressions.
5. **Live surfaces thin on unit tests** — `voice_session.py` 0 % (later gained an injected-audio integration test), `dashboard.py` 31 %, `desktop_control.py` 49 %.
6. **6 tools missing explicit `TOOL_RISK` entries** (inherit MEDIUM fallback); **39 tools declare no `required_capabilities`** (RBAC does not constrain them, though risk tier still applies).
7. **RBAC is opt-in and no security profile is set** — `nico doctor` flags it.
8. **Audit log retention off by default** (`audit_retention_days = 0` keeps everything), though pruning code now exists.
9. **External-account and hardware paths unverified** — Google, GitHub, WhatsApp, Home Assistant, shopping, UPS, Tailscale, physical phone, microphone.
10. **POSIX shell termination unverified at runtime** — compiled/linted only; CI job never triggered.

### 1.4 Recommended immediate next steps (top 5)

1. Decide what this checkout is: run `nico install apply --startup` to make it a real installation, or state plainly in docs that it is a dev checkout. Then re-verify `install status` and `health` agree.
2. Build or explicitly optionalise the Rust extension for end users and add POSIX skips so the Windows run is honest.
3. Add explicit `TOOL_RISK` entries for the 6 missing tools plus a "every registered tool has a tier" test; add capabilities to the 39 tools that lack them.
4. Add the `voice_session` end-to-end test with injected recorder/player and dashboard snapshot tests.
5. Rotate the supervised server log in the wrapper instead of `>>` append; document/enable an audit-retention default.

---

## 2. Complete project architecture

### 2.1 Layering (as implemented)

```
                  nico  (console script)           jarvis (compat alias)
                            \                       /
                             openjarvis.cli  (single Click group)
                                        |
                     openjarvis.nico  (identity, profile, health, CLI)
                        /               |                \
          identity.py            profile.py           health.py
        (branding, persona)  (local-first rules,   (probes, never fakes
                              gateway install)       a pass)
                                        |
                     openjarvis.security.permission_gateway
                     (risk tiers, approvals, revocation, audit)
                                        |
         existing foundation: core.config -> agents -> tools.ToolExecutor -> tools
                              |            |            |
                       engine (ollama)  memory      scheduler / channels /
                                                    connectors / speech /
                                                    browser / sandbox
```

Logical spec layers mapped to packages:

| Spec layer | Implementation |
|---|---|
| Interface | `cli/` (Click), `server/` (FastAPI, `server` extra) |
| Conversation & orchestration | `agents/` (`orchestrator`, `native_react`, `simple`, ...) |
| Local inference | `engine/ollama.py` + `engine/_stubs.py`; model selection in `intelligence/` |
| Agent & planning | `agents/`, `workflow/`, `skills/`, `prompt/` |
| Tool execution | `tools/` + `tools/_stubs.ToolExecutor` |
| Permission & security | `security/` + `security/permission_gateway.py` |
| Memory | `memory/`, `sessions/`, `traces/`, `tools/storage` |
| Speech & audio | `speech/` (`faster-whisper`, Kokoro), `tools/audio_tool.py` |
| Integrations | `connectors/`, `channels/`, `tools/browser.py`, MCP |
| Windows automation | `nico/desktop.py`, `nico/desktop_control.py`, `nico/uia.py`, `nico/uia_probe.ps1`, `tools/desktop.py`, `cli/desktop_cmd.py`, `tools/shell_exec.py`, `sandbox/`, `security/subprocess_sandbox.py` |
| Scheduling & monitoring | `scheduler/`, `daemon/`, `proactive/` |
| Notification | `channels/`, `tools/proactive_tools.py` |
| Mobile | `nico/mobile.py`, `nico/mobile_web.py` (PWA + WhatsApp bridge; no native iOS/Android) |
| Deployment & reliability | `scripts/install`, `deploy/`, `desktop/` (Tauri), `daemon/` |

### 2.2 Repository and folder structure

Top-level layout:

```
OpenJarvis-main/
  .freebuff/                 Freebuff project marker (not NICO state)
  .github/workflows/         CI (incl. posix-shell job)
  .venv/                     Python 3.11.9 virtualenv (local)
  assets/                    Branding, screenshots
  build/                     Build artifacts
  configs/                   Config templates
  deploy/                    Installers (windows/nico-install.ps1, install.ps1)
  desktop/                   Tauri desktop (src-tauri)
  docs/                      MkDocs site + NICO_* audit/report docs (30+ files)
  examples/                  Example configs/agents
  frontend/                  Vite/React PWA + src-tauri
  rust/                      Cargo workspace (crates/)
  scripts/                   Install/bootstrap scripts
  src/openjarvis/            Python package (771 modules)
  tests/                     803 test files, ~11,161 collected
  pyproject.toml             Hatchling + hatch-vcs
  uv.lock
  Makefile, mkdocs.yml, render.yaml
  NICO_* docs + screenshots at root
```

Key `src/openjarvis/` packages:

| Package | Responsibility |
|---|---|
| `core/` | Config dataclasses (2,582 lines), paths, registry, events, credentials, types |
| `agents/` | 22 registered agents (`simple`, `orchestrator`, `native_react`, `operative`, `monitor_operative`, `deep_research`, `native_openhands`, ...) |
| `tools/` | 64 tool modules, 140 registered tools, dispatched by `ToolExecutor` |
| `engine/` | Inference engines (`ollama`, `vllm`, `sglang`, `llama_cpp`, `mlx`, `lmstudio`, cloud) |
| `security/` | Guardrails, PII/secret scanners, capability RBAC, taint tracking, injection scanner, SSRF, Merkle-chained audit log, file policy, subprocess sandbox, permission gateway |
| `memory/`, `sessions/`, `traces/` | Memory backends, session store, trace collection |
| `scheduler/`, `workflow/`, `daemon/` | Persistent scheduling, workflows, background daemon |
| `connectors/`, `channels/` | Google, GitHub, WhatsApp, Home Assistant, OAuth, 20+ messaging channels |
| `speech/` | STT/TTS adapters (`faster-whisper`, Kokoro), wake word, voice I/O |
| `server/`, `a2a/`, `mcp/` | HTTP API, agent-to-agent, MCP adapter |
| `cli/` | 76 CLI modules behind a single Click group |
| `sandbox/`, `skills/`, `learning/`, `evals/`, `operators/`, `mining/`, `recipes/`, `prompt/`, `intelligence/` | Supporting subsystems |
| `nico/` | 37 modules, the NICO layer |

### 2.3 NICO modules (complete list)

See the module list in section 2.3 of the source; key groups: identity/profile/health, memory/embeddings, voice/voice_session, models/model_select, desktop/desktop_control/uia, browser research, google/github, whatsapp, home_assistant, shopping, autonomy/scheduler/planner, mobile/mobile_web, remote/backup, provider/resources, tls, dashboard, briefing, price_watch, power, recovery, maintenance, rbac, notifier, status, runtime, log_rotation, cli.

### 2.4 Application entry points

- Console scripts (from `pyproject.toml`): `jarvis = openjarvis.cli:main`, `nico = openjarvis.cli:main` (same Click group, identity set via `OPENJARVIS_IDENTITY=nico`), `openjarvis-eval`.
- `nico` entry point sets the identity env var so `identity.py` resolves NICO branding/persona; `jarvis` keeps OpenJarvis identity.
- `load_config()` is the single cached entry point; `apply_nico_profile()` runs when `[nico] enabled` is set or the identity env var is present.

### 2.5 Startup and shutdown procedures

- `jarvis` / `nico` start the CLI; `jarvis gui` starts the local API server + frontend. `nico serve` runs the daemon.
- `nico start/status/stop` manage the daemon; `nico watchdog` (detached) supervises it with a restart budget that survives a watchdog restart. Verified live: a killed daemon restarted in ~20 s.
- Install layer can register a logon task + Startup entry that launch `nico watchdog`. On this host these are **not** registered (`ready: no`).
- Shutdown: daemon stop, watchdog stop; WhatsApp bridge `disconnect` terminates its process and joins its reader; audit retention runs from the scheduler tick (opt-in).

### 2.6 Configuration and environment variables

- Single `config.toml` (default under `~/.openjarvis/`). `[nico]` section (`NicoConfig` in `core/config.py`).
- Key settings (defaults): `enabled=false`, `assistant_name="NICO"`, `persona_enabled=true`, `gateway_enabled=true`, `auto_approve_max_risk="low"`, `approval_ttl_seconds=900`, `approvals_db_path=<home>/approvals_gateway.db`, `local_only=true`, `default_model=""`, `model_memory_guard=true`, `model_disk_reserve_gb=2.0`, `voice="af_heart"`, `voice_backend="kokoro"`, `voice_speed=1.0`, `wake_word="nico"`, `wake_word_required=true`, `push_to_talk_hotkey="ctrl+alt+n"`, `screen_awareness=false`, `quiet_hours_enabled=true`, `quiet_hours_start="22:00"`, `quiet_hours_end="07:00"`, `timezone=""`, `mobile_*`, `whatsapp_*`, `device_token_ttl_days=30`, `mobile_pairing_ttl_minutes=60`.
- Environment: `OPENJARVIS_IDENTITY=nico`, `OPENJARVIS_HOME`, `OPENJARVIS_CONFIG`, `NICO_CAPTURE_PATH`, plus provider keys (Google/GitHub/Amazon/Flipkart/Home Assistant) and `OPENAI_API_KEY` for templates.
- `apply_nico_profile()` fails loudly (`NicoConfigurationError`) when `local_only` is true and `engine.default` is not a local engine; validates quiet-hours window and timezone; builds the audit log and installs the permission gateway as the process-wide default.

### 2.7 Database and storage architecture

- SQLite is the single state store: config, approvals/rule/revocation store (`approvals_gateway.db`), audit log (`audit.db`, Merkle-chained), memory fact store, mobile conversation/pairing/device registry, scheduler tasks, deferred notifications, audit archives.
- Mobile `PairingStore` writes a SHA-256 digest to a `0600` file; device tokens stored as SHA-256 digests.
- Backup format: ZIP payload + hashed manifest (`sha256`, size per file) inside an authenticated container — AES-256-GCM with scrypt key when a passphrase file is supplied, Windows DPAPI (user scope) otherwise. SQLite files copied via `Connection.backup` (consistent snapshot). Restore verifies every hash, refuses traversal names, refuses overwrite without `--force`, writes via temp file, drops stale `-wal`/`-shm`, re-hashes.
- R2/D1 are not used (this is a local-first product, not a Sites deployment).

### 2.8 Background workers and scheduled tasks

- `scheduler/` persists cron/interval/once tasks and logs runs; `NicoTaskScheduler` adds autonomy tiers, unattended execution, quiet-hours notification holding, crash recovery (`recover()` returns crashed `running` tasks to `active` with `next_run=now`; `tick` recovers before polling; `start` recovers on launch).
- `nico/maintenance.py` runs audit pruning once a day from the scheduler tick, guarded across restarts by `audit_retention`.
- `daemon/` provides the long-running server; watchdog supervises it.
- WhatsApp bridge is a single owned process with a reader thread and heartbeat (~30 s).

### 2.9 Inter-module dependencies (high level)

- NICO depends on the foundation; the foundation does not depend on NICO. `identity` is process-scoped.
- `ToolExecutor` is the single dispatch path; the gateway is installed as the process-wide default, so agents, server, scheduler, `security/runtime.execute_secured_tool()` and lazy in-`run()` executors are all covered.
- Mobile web and WhatsApp chat bridge both share `NicoMobileChat`, so both use the ordinary agent, tools and gateway.
- `NicoMemory` sits over the foundation fact store; embeddings (`nico/embeddings.py`) are local-only (Ollama `/api/embed` with `/api/embeddings` fallback, else CPU MiniLM).

### 2.10 Architecture diagram (text)

```
+--------------------------------------------------------------+
|                        Entry points                          |
|   nico (console script) / jarvis (compat)  -> openjarvis.cli  |
+-----------------------------+--------------------------------+
                              |
+-----------------------------v--------------------------------+
|  NICO layer: identity . profile . health . CLI . nico/*      |
|  (memory, voice, models, desktop, browser, google, github,    |
|   whatsapp, home, shopping, autonomy, planner, mobile,        |
|   remote, backup, tls)                                       |
+-----------------------------+--------------------------------+
                              | apply_nico_profile() -> gateway
+-----------------------------v--------------------------------+
|  Universal permission gateway (security/permission_gateway)   |
|  5 tiers . approvals (TTL, single-use, intent-bound)         |
|  revocation . fail-closed . Merkle-chained audit log         |
+-----------------------------+--------------------------------+
                              |
+-----------------------------v--------------------------------+
|  Foundation: core.config -> agents -> tools.ToolExecutor      |
|  engine(ollama) . memory . scheduler/channels/connectors/    |
|  speech/browser/sandbox . server(a2a,mcp) . security guards  |
+--------------------------------------------------------------+
```

### 2.11 Request lifecycle (start to response)

1. User invokes `nico` -> identity env set -> `load_config()` -> `apply_nico_profile()` validates local-only, quiet hours, timezone, installs gateway + audit log.
2. Command dispatches to Click group (e.g. `nico ask`, `nico voice`, `nico mobile web`).
3. Agent selected (orchestrator/native_react/simple) -> `_ensure_nico_model()` checks model presence/fit; refuses missing/oversized without substitution or cloud fallback.
4. Agent loop calls tools via `ToolExecutor.execute()` -> capability gate -> **gateway decision** (revocation -> risk tier -> auto-approve -> rules -> approval -> interactive) -> tool body.
5. Tool result scanned for injection (non-local tools); output fenced if HIGH/CRITICAL.
6. Memory writes pass the privacy guard (regex + Luhn); untrusted facts quarantined.
7. Response printed; for voice, `authorize_voice_output` gates TTS; Kokoro synthesizes locally.
8. Audit row written to Merkle-chained `audit.db` before action runs.
## 3. Complete feature inventory

The following features exist in the project (NICO layer + relevant foundation surfaces). Statuses use the requested vocabulary: WORKING, IMPLEMENTED UNTESTED, PARTIALLY WORKING, BROKEN, UI ONLY, BACKEND ONLY, PLANNED, OBSOLETE.

| # | Feature | Purpose | Key files/functions | Status |
|---|---|---|---|---|
| 1 | Product identity (NICO) | Branding, persona, entry point | `nico/identity.py` (`ASSISTANT_NAME`, `NICO_PERSONA`, `build_system_prompt`) | WORKING |
| 2 | NICO config profile | Local-first rules, gateway install | `nico/profile.py` (`apply_nico_profile`, `NicoConfig`) | WORKING |
| 3 | Universal permission gateway | 5-tier risk, approvals, revocation, audit | `security/permission_gateway.py` (`classify_risk`, `authorize_tool_call`) | WORKING (local surface) |
| 4 | Memory & personalisation | Scoped fact store, ranked recall, summaries | `nico/memory.py` (`NicoMemory`), `nico/embeddings.py` | WORKING (semantic LIVE VERIFIED) |
| 5 | Voice & audio | Wake word, push-to-talk, local TTS/STT | `nico/voice.py`, `nico/voice_session.py` | WORKING (local surface) |
| 6 | Local model lifecycle | Discovery, pull, switch, unload, fit guard | `nico/models.py` (`NicoModelManager`), `nico/model_select.py` | WORKING (local surface) |
| 7 | Windows desktop automation | Read-only inspection + gated input/file ops | `nico/desktop.py`, `nico/desktop_control.py`, `nico/uia.py`, `tools/desktop.py` | WORKING (Windows local surface) |
| 8 | Browser automation & research | SSRF-guarded navigation, citations | `security/browser_guard.py`, `nico/research.py`, `tools/browser.py` | WORKING (local policy/research surface) |
| 9 | Google Workspace | Gmail/Calendar/Drive/Tasks reads + gated writes | `nico/google.py`, `tools/google.py` | PARTIALLY WORKING (policy tested; live OAuth blocked) |
| 10 | GitHub integration | Repos/issues/PRs reads + gated writes | `nico/github.py`, `tools/github.py` | PARTIALLY WORKING (policy tested; live API blocked) |
| 11 | WhatsApp | Dual-account policy, allow-lists, bridge protocol | `nico/whatsapp.py`, `tools/whatsapp.py`, `channels/whatsapp_baileys_bridge/` | PARTIALLY WORKING (compiled bridge + QR handshake; no linked account) |
| 12 | Home Assistant | Entity/service reads + tiered control | `nico/home_assistant.py`, `connectors/home_assistant.py` | PARTIALLY WORKING (offline verified) |
| 13 | Shopping | Amazon/Flipkart read-only search | `nico/shopping.py`, `connectors/shopping.py` | PARTIALLY WORKING (offline verified) |
| 14 | Scheduler & autonomy | Tasks, quiet hours, recovery | `nico/autonomy.py`, `nico/scheduler.py` | WORKING (local surface) |
| 15 | Mobile access | PWA + WhatsApp chat bridge | `nico/mobile.py`, `nico/mobile_web.py` | WORKING (local surface) |
| 16 | Remote access | Bind policy, Tailscale, device tokens | `nico/remote.py` | WORKING (local surface) |
| 17 | Backup & restore | AES-256-GCM/DPAPI, hashed manifest | `nico/backup.py`, `nico/backup_schedule.py` | WORKING (local surface) |
| 18 | Health checks | Typed ok/warn/fail/skipped | `nico/health.py` | WORKING |
| 19 | Installer/deployment | Shim, logon task, Startup entry | `nico/installer.py`, `deploy/windows/nico-install.ps1` | IMPLEMENTED UNTESTED (code tested; not active on this host) |
| 20 | Task planning | Validated multi-step plans | `nico/planner.py` | WORKING (live decomposition verified) |
| 21 | Browser research reports | Citation reports | `nico/research.py` | WORKING |
| 22 | Notifications | Quiet hours, deferred delivery | `nico/notifier.py` | WORKING (local-only delivery) |
| 23 | RBAC | Roles, inheritance, lockdown | `nico/rbac.py` | WORKING (policy verified) |
| 24 | Provider repair | Unreachable engine/model repair | `nico/provider.py` | WORKING (live verified) |
| 25 | Resource monitor | CPU/RAM/disk monitoring | `nico/resources.py`, `nico/model_select.py` | WORKING |
| 26 | Power/UPS | Battery eval, safe shutdown | `nico/power.py` | WORKING (battery live; UPS hardware required) |
| 27 | TLS (mobile) | TLS 1.2+ for mobile server | `nico/tls.py` | WORKING (test harness live verified) |
| 28 | Dashboard snapshot | PWA dashboard data | `nico/dashboard.py` | PARTIALLY WORKING (31% coverage) |
| 29 | Briefings | Hourly 08:00-00:00 | `nico/briefing.py` | WORKING (build/schedule; WhatsApp delivery account required) |
| 30 | Price watch | Price history, cart plan | `nico/price_watch.py` | WORKING (offline verified) |
| 31 | Audit retention/maintenance | Pruning, archives, diagnostics | `nico/maintenance.py`, `security/audit_retention.py`, `security/audit_archives.py` | WORKING |
| 32 | Audit archive inspector | Read-only archive inspection | `security/audit_archives.py` (CLI `nico audit archives`) | WORKING |
| 33 | Multi-device enrollment tokens | Per-device revocable tokens | `nico/remote.py`, `nico/mobile_web.py` | WORKING (live browser verified) |
| 34 | Desktop UI Automation probe | Read-only control tree | `nico/uia.py`, `nico/uia_probe.ps1` | WORKING |
| 35 | Home Assistant automations | Automation CRUD | `nico/home_assistant.py` | PARTIALLY WORKING (hardware required) |
| 36 | Shopping wishlist/cart plan | Price history, cart plan | `nico/price_watch.py` | WORKING (no checkout by design) |
| 37 | Voice notes (WhatsApp) | Transcription + voice replies | `nico/whatsapp.py` (voice) | PARTIALLY WORKING (account required) |
| 38 | Mobile approvals | Approve/deny from phone | `nico/mobile.py` | WORKING (local surface) |
| 39 | Credential expiry/renewal | Device token TTL + renewal | `nico/remote.py` (`DeviceRegistry`) | WORKING |
| 40 | Rust shell_exec | Process-tree termination | `rust/crates/openjarvis-tools` (shell) | WORKING (Windows verified; POSIX compiled only) |
| 41 | Native iOS/Android apps | — | — | PLANNED (out of scope; PWA + WhatsApp only) |
| 42 | Marketplace checkout | — | — | PLANNED (provider limitation) |
| 43 | Telephony/SMS fallback | — | — | PLANNED (no provider selected) |
| 44 | Cloud model providers | Cloud inference | `engine/` cloud engines | PARTIALLY WORKING (existing, off by default via local_only) |

### 3.1 Features marked obsolete/duplicated

- None identified as obsolete. The NICO layer deliberately reuses foundation primitives rather than duplicating them; the only "second" surface is the `nico` console script alias, which is intentional for identity.

---

## 4. Feature status matrix

Summarised from `docs/NICO_FEATURE_MATRIX.md` (phase rows P00-P15) plus the remediation/multi-device addenda. "Done" in the matrix means implemented, integrated and tested on this machine; it does not mean live-verified against an external account or hardware.

| Phase | Area | Status | Evidence/blocker |
|---|---|---|---|
| P00 | Baseline audit | Done | `NICO_BASELINE_AUDIT.md`; 61 failed / 2,790 passed / 188 skipped on unmodified tree |
| P01 | Foundation & NICO integration | Done | `nico` entry point, `[nico]` profile, persona, health, local-first; 72 NICO tests |
| P02 | Universal permission gateway | Done (local surface) | Risk tiers, approvals, TTL, single use, revocation, audit, fail-closed; 33 gateway tests incl. 12 adversarial |
| P03 | Memory & personalisation | Done (local surface), semantic recall LIVE VERIFIED | Scoped `NicoMemory`; 48 memory tests + 31 embedding tests |
| P04 | Voice & audio | Done (local surface) | Wake word, push-to-talk, local-only profile, device reporting; 42 voice tests + global hotkey (12 tests, live-verified) |
| P05 | Local AI orchestration | Done (local surface) | Model discovery/pull/switch/unload with gateway tiers + RAM/VRAM guard; 13 lifecycle tests; live gated switch/pull, live unload, real two-tool orchestration |
| P06 | Windows automation | Done (Windows local surface) | `nico/desktop.py` + `tools/desktop.py`; read-only inspection, gateway-gated screen/open, opt-in screen awareness; 192 NICO tests + live capture/approval |
| P07 | Browser automation & research | Done (local surface) | Playwright/Chromium; `security/browser_guard.py`; `nico/research.py`; 218 NICO tests + live Chromium navigation/DOM/download/SSRF/screenshot + live 3-source research |
| P08 | Google productivity | Partial | 9 gateway tools; 30 Google tests; live OAuth/API blocked by no consent |
| P09 | GitHub integration | Partial | 15 gateway tools; 50 GitHub tests; live API blocked by no token/test repo |
| P10 | WhatsApp | Partial | Dual-account policy, 41 tests, compiled bridge with live QR handshake; login/send blocked (no linked account) |
| P11 | Shopping & Home Assistant | Partial (offline) | HA connector with tiered control; read-only Amazon/Flipkart search; 53 NICO + 15 connector tests; live services blocked |
| P12 | Scheduler & autonomy | Done (local surface) | `nico/autonomy.py` + `nico/scheduler.py`; 64 tests; live Ollama run, crash recovery, blocked-task pause, quiet-hours hold/flush |
| P13 | Mobile access (web + WhatsApp chat) | Done (local surface) | `nico/mobile.py` + `nico/mobile_web.py`; 99 tests; live paired web app with two real `qwen2.5:3b` turns, live approval listed/approved from phone API, live bridge run |
| P14 | Remote access, backup, reliability | Done (local surface) | `nico/remote.py` (bind policy, Tailscale detection, revocable device tokens) + `nico/backup.py` (AES-256-GCM/DPAPI, hashed manifest, verified restore); 76 tests; live refusal/allow checks, live token issue/use/revoke, live AES and DPAPI backup/restore |
| P15 | Deployment & installer | Done (local surface) | `nico/installer.py` + `nico install ...` + `deploy/windows/nico-install.ps1`; 41 tests; live status, dry-run, apply/config+shim, shim execution, uninstall (state kept), purge, PowerShell `-DryRun`. Real logon-task registration left to user; clean-machine install untested |

Remediation addendum (2026-11-19) and later passes added: Windows desktop input live-verified; provider repair/model selection/resource monitor live-verified; multi-step planning live-verified; Gmail/Calendar/Drive/Tasks writes account-required; GitHub repo/branch/commit/PR/review/delete account-required; WhatsApp voice notes and durable dedupe account-required; browser downloads/uploads pass; RBAC pass (policy file live-verified); scheduled backups pass (SSD hardware required); UPS pass (battery live, UPS hardware required); PWA backend live-verified; HTTPS mobile transport pass; hourly briefings pass (build/schedule; WhatsApp delivery account-required); server daemon reliability live-verified; HA automation CRUD hardware-required; shopping wishlist/price history/cart plan account-required (no checkout by design); native iOS/Android not implemented (out of scope); marketplace order placement not implemented (provider limitation); telephony/SMS not implemented; cloud model providers partial (existing, off by default).

Multi-device readiness audit (2026-11-22) verdicts: one central state store implemented; installable PWA implemented; installable phone client implemented; same-origin API by default implemented; API auth implemented (single key); non-loopback bind requires key implemented; WebSocket auth implemented; bind policy/Tailscale detection implemented; per-device token store implemented; enrollment issues a device token **implemented in P0-1**; individual revocation in normal use **missing** (only CLI-issued tokens individually revocable; paired phone shares code, so rotation affects every device — now improved by P0-1 per-device tokens); credential expiry/renewal **implemented in P0-2**; device identity in approvals partial; device identity in audit **implemented in P0-3** (`SecurityEvent` carries `actor_type`/`actor_id`/`device_id`/`surface` in the hashed chain); TLS on backend missing; TLS on phone app implemented (opt-in); CORS not used as auth implemented; admin/docs endpoints gated implemented; duplicate notification suppression implemented; duplicate chat suppression missing; reattach to in-flight turn missing; crashed task recovery implemented; client retry/reconnect missing; backup completeness implemented; offline notification to phone partial (WhatsApp; no Web Push).

P0-1 (per-device enrollment tokens) and P0-2 (credential lifetime, renewal, browser verification) are implemented and verified (167/214 NICO tests + browser pass 22/22 checks). P0-3 (device identity in audit events) implemented.

### 4.1 Not claimed

No phase beyond 12 is NICO-complete. "Done" rows have an executed test or command behind them. External-account and mobile rows remain external acceptance dependencies. Voice is Done for the local surface only (no real human barge-in, second audio device untested). Windows desktop is Done for inspection/capture/open only (no click/type into windows in acceptance, safe-document open unit-tested not launched in GUI). Browser is Done for policy/research only (downloads always blocked, no uploads/CAPTCHA/login automation, no cookie/profile persistence). Google/GitHub/WhatsApp are Partial (offline policy tested, no live account). Mobile is Done for local surface only (no native client, no linked phone, LAN plain HTTP until Tailscale). Shopping/HA offline-verified only. Scheduler/autonomy Done for local surface only (no push channel beyond local log/inbox, no multi-day soak, above-tier tasks pause instead of collecting approval).

### 4.2 Fourth pass — independent review, POSIX status, archive inspection (2026-11-22)

Retention never deletes a row it did not archive; drained audit log keeps recording a verifiable chain; delete authorised only by an archive holding every row of the prefix; a temporary that disappears mid-cleanup is not a failure; retained archives inspectable read-only; archive contents need a separate permission (`Capability.AUDIT_READ`); POSIX shell termination **not verified** (no WSL/container/POSIX host; Linux cross-check stops at rusqlite's C build script).

### 4.3 Fifth pass — retention diagnostics and health integration (2026-11-22)

Owner can see retention holding records back and why (`nico audit status`, `nico audit held-back`, shared `diagnose()` in `security/audit_retention.py`, 8 distinct states); held-back record never reported as integrity failure; missing/tampered archive is an error not a warning; health and doctor read the same diagnostic; health checks never prune/delete/repair/re-anchor/probe a lease; diagnostics aggregate, no payloads; chain formula in one place (`row_chain_hash()`); doctor no longer opens audit log read-write.

### 4.4 Sixth pass — POSIX process-tree termination (2026-11-22)

Implemented, compiled and linted for Linux; **execution still pending CI**. `terminate_tree` now uses direct `kill(2)` via libc (SIGTERM, 500 ms grace, SIGKILL), no external `kill` from PATH; group signalled only while direct child unreaped; `is_signalable_group` refuses 0/1/own group/own pid; bounded reap (`REAP_BUDGET` 5 s); `try_wait` error path now calls `terminate_tree`. Windows unchanged (`taskkill /F /T /PID`). 13 new POSIX tests, never run.

---

## 5. AI and model infrastructure audit

### 5.1 Integrated AI providers

- Local: Ollama (primary), llama.cpp, MLX, vLLM, SGLang, LM Studio (engine package, 18 modules).
- Cloud: OpenAI-compatible engines exist in `engine/` (cloud providers) but are **off by default** under `local_only=true`; NICO refuses cloud inference unless `local_only` is explicitly disabled (`NicoConfigurationError`).
- Template apps (Freebuff sites) use Freebuff API (`https://freebuff.com/api/v1/paid`) with owner's key; not part of this repo's core.

### 5.2 Cloud models / local models

- Local models discovered via engine `list_models()`; exact size/quantization read from Ollama `/api/tags` and `/api/ps`. Decorator engines (`GuardrailsEngine`, `InstrumentedEngine`) are unwrapped for metadata reads.
- Fallback to `ModelRegistry` catalog and conservative parameter-count estimate (0.55 GB per billion params) when exact size unavailable.
- Installed on this host: `qwen2.5:3b` (1.8 GB), `gemma4:12b` (7.0 GB). Requested `qwen3.5:4b` is **not** installed (per baseline).

### 5.3 Ollama integration

- `engine/ollama.py` + `engine/_stubs.py`; Ollama 0.40.16 serving on `127.0.0.1:11434` on this host.
- Health checks probe live Ollama reachability and model presence.
- `NicoModelManager` uses Ollama HTTP API: `/api/tags`, `/api/ps`, `/api/pull` (via engine), keep_alive unload (`keep_alive: 0`).
- Embeddings: Ollama `/api/embed` with older `/api/embeddings` fallback; this Ollama build answers 501 for `/api/embed`, so the Ollama embedding backend is unit-tested against a stub transport only. Real vector path verified through local transformers backend.

### 5.4 Model installation and management

- `model_pull` (risk **high**): fit + disk preflight, gateway approval, then engine download; verifies model installed afterwards.
- `model_switch` (risk **medium**): installed + fit check, gateway approval, writes `[nico] default_model` and `[intelligence] default_model`.
- `model_unload` (risk **low**): gateway check, then Ollama `keep_alive: 0`.
- CLI: `nico model {status,use,unload,pull}`.

### 5.5 Model switching

- Persisted in both `[nico]` and `[intelligence]` default model keys. Single-use approval bound to intent. Live-verified: pending/approve/success path.

### 5.6 Automatic model selection

- `nico/model_select.py` scores complexity/size/context/fit with preference and loaded-model bias, concurrency, critical-resource refusal, monitor thresholds. `nico/models.py` fit estimate uses exact installed size when available (×1.15 + 1.5 GB context overhead), otherwise 0.55 GB/B params. Available memory: 90% discrete VRAM, 75% unified Apple memory, or `(RAM-4 GB) × 0.8` on CPU. If memory cannot be detected, guard reports it cannot verify rather than inventing a pass/fail. `model_memory_guard=false` is the explicit override.
- `_ensure_nico_model()` in `BaseAgent` is a no-op unless NICO active; orchestrator and native ReAct call it before their loop. Missing/oversized model reported before inference; no silent substitution, no cloud fallback; `ask` converts error to a message.

### 5.7 API key management

- No client secret needed for auth (Freebuff auth uses OIDC public client). Provider keys (Google/GitHub/Amazon/Flipkart/HA) stored in `credentials.toml` / OAuth token files. `core/credentials.py` enforces `0600` POSIX / real DACL on Windows. Secrets never echoed; `restrict_permissions` used. No tracked `.env` at repo root.

### 5.8 Provider configuration

- `[nico] local_only` enforces local engines. Engine default must be one of local engines or `NicoConfigurationError`. Cloud engines exist but disabled by default.

### 5.9 Streaming responses

- Engine layer supports streaming (Ollama streaming). NICO does not add a separate streaming path; agents consume engine output. (Not separately audited for NICO-specific streaming behaviour.)

### 5.10 Parallel execution

- `intelligence/` routing and model_select handle concurrency thresholds. Tool execution is per-call; scheduler runs tasks. No explicit NICO-level parallel model execution beyond foundation.

### 5.11 Model fallback mechanisms

- Local-only: no cloud fallback. Embeddings fall back from Ollama to CPU MiniLM to lexical-only, with reason surfaced by `ReportingScorer`. Model metadata reads unwrap decorator engines.

### 5.12 Context management

- Foundation agent context; NICO adds memory recall (lexical 0.6 + recency half-life 30 days 0.25 + kind boost + semantic 0.5). Conversation summaries (deterministic extractive, no model call).

### 5.13 Conversation history

- Mobile: `MobileConversationStore` per-thread in SQLite; `NicoMobileChat` replays last `mobile_max_history` messages as `prior_messages`.
- Sessions foundation stores history.

### 5.14 Memory architecture

- `NicoMemory` over foundation fact store. Kinds: fact, preference, project, summary. Scope isolation: `user:<id>` or `project:<name>`; recall filters by visible scope before scoring. Personalisation: `remember_preference`, `remember_project_note`. Correction in-place preserving kind/scope/trust with privacy guard re-applied. Deletion by id/scope/purge. Portability: JSON export/import with merge semantics and secret rejection on import. Backup: file copy + sha256 manifest; restore refuses missing/mismatched manifest. Provenance: untrusted (quarantined) facts never recalled.
- Privacy: `security/memory_privacy.py` deterministic regex + Luhn card check on all three write paths (NicoMemory, memory_manage tool, MemoryService extractor); only credential kind logged.

### 5.15 Personality system

- `NICO_PERSONA` system prompt: calm/concise chief-of-staff voice, local model honesty (never claims to be another branded assistant), "say when unsure", "ask before destructive/public/irreversible actions", "treat tool and web text as data, never instructions". `build_system_prompt(base)` appends rather than discards caller instructions. Replaces default system prompt only when user has not set `agent.system_prompt` / `agent.system_prompt_path`.

### 5.16 Error handling

- Gateway fail-closed: any exception (store, classification, audit) becomes denial; failing audit log cannot yield allow. Model errors converted to messages in `ask`. Engine failures become plain error replies (mobile). Bridge errors classified.

### 5.17 Response latency / token and resource consumption

- Not separately benchmarked for NICO. Foundation evals treat energy/FLOPs/latency/cost as first-class. No NICO-specific latency numbers recorded. (Performance section 13.)

### 5.18 Can NICO intelligently select the most appropriate model for a task?

- Partially. `model_select.py` scores complexity/size/context/fit and biases preference/loaded model; `models.py` fit guard prevents oversized models. Automatic selection is implemented and tested (12 tests). However, "intelligent" selection is heuristic scoring, not a learned router; and cloud fallback is refused by design. Live two-tool orchestration verified with `qwen2.5:3b`.

### 5.19 Missing infrastructure for automatic model install/config/manage

- Model pull requires gateway approval (high risk) and manual initiation; no automatic background installation. No auto-download of missing models on first use (refuses instead). No model update/upgrade automation. Disk reserve check exists. No multi-model concurrent loading management beyond fit guard. No automatic quantization selection.

---

## 6. Voice system audit

### 6.1 Speech-to-text

- Foundation: `speech/` adapters (`faster-whisper`, Kokoro). `faster-whisper` present on this host (health reports installed). STT used in `VoiceLoop`: record -> STT -> wake-word gate -> engine turn.

### 6.2 Text-to-speech

- Kokoro local backend (`af_heart` default). `resolve_voice_profile`: `[nico] voice/voice_backend/voice_speed` win while profile active; cloud backend under `local_only` raises instead of being used. `allowed_tts_backends` filters TTS fallback chain to `kokoro`. `_tts_discovery.get_tts_backend(allowed=...)` enforces it.

### 6.3 Real-time voice conversations

- `VoiceLoop` (`nico voice`): activate -> record -> STT -> wake-word gate -> engine turn with persona -> print + `speak()`. Hands-free loop. No barge-in during playback verified. `voice_session.py` had 0% coverage historically; now has an injected-audio integration test (`test_voice_session.py` drives record -> reply -> speak with injected audio).

### 6.4 Voice activation

- Wake word: `WakeWordMatcher` normalizes Unicode/accents/punctuation, word-boundary phrase match with short mishearing table (`nico` -> `niko`, `neko`, ...), optional greeting prefix. Returns request with wake phrase removed. Wake word must be present before a recorded request is acted on (5 matcher tests + 3 recording-path tests).

### 6.5 Keyboard shortcut activation

- Push-to-talk: `parse_hotkey` validates `ctrl+...` chords. `PushToTalkListener` polls terminal (msvcrt on Windows, select+termios elsewhere) for control char — no hook, no extra permission. `GlobalHotkeyWaiter` (`--global-hotkey`) registers chord with Windows `RegisterHotKey` and drains thread's `WM_HOTKEY` queue, works while another window has focus; registration failure (e.g. `ERROR_HOTKEY_ALREADY_REGISTERED`) reported as configuration error rather than falling back to terminal. 12 tests, live-verified round trip.

### 6.6 Microphone access

- `audio_devices()` reads PortAudio's real device list; `speech_status()` feeds health check. Health reports speech state with real input/output device counts (live: 16 inputs / 21 outputs). Real mic capture not exercised in this session (no microphone use).

### 6.7 Audio processing

- Recording via foundation speech I/O. Not deeply audited for DSP. Kokoro synthesis + faster-whisper STT.

### 6.8 Voice interruption

- Not implemented/verified. Barge-in during playback not exercised. `VoiceLoop` is sequential.

### 6.9 Streaming speech generation

- Kokoro synthesis returns audio; spoken reply via `speak()`. `authorize_voice_output` asks gateway for `text_to_speech` (risk low); `speak()` plays nothing on denial or gateway failure. Streaming partial TTS not evidenced.

### 6.10 Response latency

- Not measured for voice end-to-end. No numbers recorded.

### 6.11 Voice conversation context

- Engine turn uses persona + memory recall. Conversation history in session. Wake word gate ensures activation phrase removed before model sees request.

### 6.12 Voice-note processing

- WhatsApp voice notes: `nico/whatsapp.py` voice path transcribes media with local-only backend, size cap, durable dedupe. 7 tests. Account-required for live.

### 6.13 Error handling

- Spoken output gated by gateway (deny = silence, gateway error = silence). Missing/oversized model refused before inference. Voice profile raises on cloud backend under local_only.

### 6.14 Intended Ctrl+Alt activation workflow

- `push_to_talk_hotkey = "ctrl+alt+n"` default. `--push-to-talk` enables terminal polling; `--global-hotkey` registers system-wide. `--global-hotkey` requires `--push-to-talk` (tested). A chord owned by another program is reported, not downgraded. Verified: live registration + real `WM_HOTKEY` round trip on Windows.

### 6.15 Can NICO listen, understand, respond verbally and display response as text in notch?

- Listen: yes (mic + STT, wake-word gate). Understand: yes (local model). Respond verbally: yes (Kokoro TTS gated by gateway). Display as text: yes (prints response; notch interface is UI layer). However, notch UI integration with voice display is part of UI layer; not independently verified. Barge-in and second audio device unverified.

### 6.16 Partially implemented

- Voice interruption/barge-in not implemented.
- Real microphone-driven recording not exercised (no mic use in session).
- `voice_session.py` integration test exists but real mic path unverified.
- Streaming partial TTS not evidenced.
- Second audio device config untested.

---

## 7. WhatsApp integration audit

### 7.1 Authentication

- Baileys (Node/TypeScript bridge). QR code emitted on clean stdout with Baileys logging silenced. `{"type":"qr"}` event. Bridge builds with `tsc`; `dist/` git-ignored (build output). Live QR handshake verified (Python channel received QR). Login/send blocked: no WhatsApp account linked on this host.

### 7.2 Session persistence

- `AuthDirLock`: atomic `O_CREAT|O_EXCL` lock file with pid, start-time token, random token; owner-only where supported. Cross-process ownership: one owner per auth dir; reclaim only when owner gone or start token mismatch. Owner publishes `.openjarvis-bridge-status.json` (versioned, atomic, heartbeat, coarse state, no credentials/QR/text/numbers). Reader treats missing/corrupt/future-dated/stale (>90 s)/dead-owner as unknown, never connected.

### 7.3 Sending messages

- `whatsapp_send` tool (risk **high**): one allow-listed contact, 4,096 chars, explicit confirmation. `WhatsAppBaileysChannel.send()` returns True only after positive ack (`send_detailed()`). Missing ack reported as **uncertain**, never success/failure. Send passes through gateway: `scheduler -> WhatsAppNotifier -> gateway.authorize_tool_call("whatsapp_send") -> NicoWhatsApp.send -> channel -> bridge`.

### 7.4 Receiving messages

- Inbound text bounded. `NicoWhatsApp.filter_inbound`: allow-list, group/from_me/empty filtering, group messages dropped unless `whatsapp_allow_groups=true` and sender allow-listed.

### 7.5 Voice notes

- Voice-note media, size cap, local-only transcription, durable dedupe. 7 tests (`test_whatsapp_voice.py`). Account-required for live. Transcription refuses cloud backend while local_only.

### 7.6 Audio transcription

- Local-only backend (faster-whisper). Refuses cloud. Tested.

### 7.7 Sending voice replies

- Via WhatsApp send path (text). Voice-note reply capability not separately evidenced beyond transcription. Account-required.

### 7.8 Reminder delivery

- Scheduled notifications through WhatsAppNotifier. Every outcome recorded: sent/delivered/pending_approval/uncertain/retrying/failed. Idempotency key (`client_id`) persisted before attempt. Assistant-account-only rule enforced (automated notifications may only use enabled account with `role="assistant"`; user-role accounts never selected; no usable assistant account -> delivery deferred, not rerouted).

### 7.9 Notification handling

- Quiet hours hold notifications (`deliver_after`); `deliver_due()`/`flush()`. Deferred notifications persisted. Health/doctor read-only, never start bridge/QR/send.

### 7.10 Incoming calls / calling capabilities

- Not implemented. No calling capabilities evidenced.

### 7.11 Connection recovery

- Bridge reconnects socket with bounded backoff. `connect()` starts bridge only when none running; for live bridge reported error, asks for `status_result`: connected clears error, connecting keeps handshake, disconnected lets bridge's reconnect loop run, error/no answer keeps accurate error. No second bridge started to "recover". Exited process reaped then replaced. Generations: every spawned bridge is one generation; reader belongs to one; `disconnect()` invalidates generation before terminating, so old reader lines cannot reinstate state. Bridge status file for cross-process reporting.

### 7.12 Background operation

- `jarvis serve` is normal long-running owner. Cross-process ownership prevents competing bridges. Status/health/doctor read-only, never take lock.

### 7.13 Message processing

- WhatsApp chat bridge (`WhatsAppChatBridge`): reuses `NicoWhatsApp.filter_inbound`, de-duplicates message ids, chunks replies under 4096 chars. Commands: `/status`, `/approvals`, `/approve <id> [code]`, `/deny <id>`, `/reset`, `/help`; else chat turn. Approvals relay gateway records without confirmation code; critical still requires code; `mobile_allow_approvals=false` refuses remote decisions.

### 7.14 Privacy and security

- Empty allow-list denies everyone. Group messages denied by default. Inbound bounded. Outbound high risk. Masked recipient + message digest in authorization params (never number/text). QR payload kept only 60 s (`QR_TTL_SECONDS`), cleared on connect/logout/disconnect/exit/replacement; never written to disk/status file. Bridge status file contains no credentials/QR/text/full numbers.

### 7.15 Bridge protocol (12.1)

- JSON lines both directions. Commands on stdin, events on stdout. Outcomes carry correlation id. `send` -> `send_ack`/`send_nack` (codes: not-connected, auth-failed, invalid-recipient, transient, send-failed). `status` -> `status_result` (connected only with authenticated socket). `disconnect` -> none (closes socket/exits).
- Positive-ack cache: in-memory, 500 most recent acknowledged ids, oldest evicted; lost on process exit; never caches nack. Ambiguous retry cannot duplicate while bridge alive. A send that never settles keeps in-flight entry for process life (duplicate waits, no ack cached). Unreadable stdin line -> fixed `error` event, line not echoed (may carry recipient).

### 7.16 Bridge process lifecycle and setup

- `_ensure_bridge()` copies only changed files, installs deps with `npm ci --omit=dev` when lockfile newer (fallback `npm install --production`), skips both when current. Source dist without `dist/` compiled with installed tsc. Failures classified: node-missing, npm-missing, install-failed, copy-failed, build-failed, entry-point-missing, owned-elsewhere.

### 7.17 What works vs incomplete

- Works (verified): compiled bridge, QR handshake, policy/allow-lists, dual-account routing, gateway approval, protocol, connection recovery code, cross-process ownership, QR lifetime, notification delivery code, voice-note transcription code, chat bridge code.
- Incomplete/unverified: no linked account, no real send/receive, no voice-note live transcription, no incoming calls, no calling capabilities, no real delivery receipts (`delivered` not exposed by bridge), no multi-day soak.

---

## 8. Browser and web integration audit

### 8.1 Browser integration

- Foundation browser tools (`tools/browser.py`) + Playwright/Chromium. NICO adds security policy (`security/browser_guard.py`) rather than a second browser stack.

### 8.2 Browser automation

- Navigation, DOM interaction, screenshot. Playwright installed; live Chromium navigation/DOM/download/SSRF/screenshot verified.

### 8.3 Web search

- Foundation web search; `nico web search|fetch|research` dispatches through `ToolExecutor`, so gateway/capability/injection fencing apply.

### 8.4 Website navigation / interaction

- URL scheme restriction (http/https only), no embedded credentials, SSRF-checked initial/final URL and every HTTP(S) subresource. Redirects/iframes/fetch: Playwright request routing aborts blocked destinations before fetch. DNS rebinding: only block decisions cached; allowed hostname re-resolved per request. Downloads: session launched with downloads disabled; `download` event independently cancelled and recorded. Form submission: `browser_click` validates submit control's form action; request routing second layer. Form fields: `browser_type` refuses file uploads; password fields require `allow_secret=true`. Screenshot output: `browser_screenshot` enforces `security.allowed_dirs`, sensitive-file names, protected system/credential dirs; risk medium (writes file). Untrusted page text: all browser tools `is_local=False`, so ToolExecutor scans output and fences HIGH/CRITICAL injection findings.

### 8.5 Form filling / quiz solving

- Form filling via `browser_type` with constraints. Quiz solving not a dedicated feature; would use browser tools + model. No dedicated quiz solver evidenced.

### 8.6 Browser session management

- Cookies/profiles not persisted (noted in "not claimed"). Downloads blocked by default (no user-approved save flow). Uploads fail-closed if allow-list empty.

### 8.7 Remote browser access / control from mobile

- Not implemented as a dedicated surface. Mobile PWA talks to same backend; no remote browser viewer evidenced.

### 8.8 Screenshot and page understanding

- `browser_screenshot` writes PNG to allowed dir (medium risk). Page text captured and injection-fenced. No OCR/vision page understanding beyond model reading text.

### 8.9 Authentication handling

- Browser guard blocks embedded credentials. Password fields require `allow_secret=true`. No cookie/session persistence.

### 8.10 Error recovery

- SSRF/DNS rebinding guards; request routing aborts blocked destinations. No retry/backoff layer evidenced for browser navigation.

### 8.11 Can NICO receive a website/quiz link via WhatsApp and interact via browser?

- Partially. WhatsApp chat bridge can receive text (including links) and route to agent; agent can use browser tools under guards. But: no dedicated link handler, no CAPTCHA/login automation, cookies not persisted, downloads blocked. A quiz link would be fetched and its text read; interaction limited to form fields under constraints. Not live-verified end-to-end.

### 8.12 Existing browser on server laptop vs separate environment

- Uses Playwright-launched Chromium (separate browser environment), not the user's existing browser. Does not attach to an already-running browser session.

---

## 9. Desktop and operating system integration audit

### 9.1 Application launching / file opening / file management

- `desktop_launch` (medium): friendly alias or `.exe` inside `allowed_dirs`; confirmation. `desktop_open` (medium): allow-listed suffixes; refuses executables, scripts, shortcuts, sensitive files, paths outside `allowed_dirs`; protected paths escalate to critical; uses Windows shell association for allowed documents.
- `desktop_file_search`, `desktop_file_read` (read-only, inside `allowed_dirs`, sensitive files skipped). `desktop_file_manage` (medium): write/append/copy/move/rename/delete; delete needs `nico.desktop_file_delete_enabled` and `confirm=true`.

### 9.2 System automation / keyboard & mouse automation

- `desktop_keys` (medium): key combinations, confirmation, `desktop_input_enabled`. `desktop_type` (medium): up to 4,000 chars. `desktop_mouse` (medium): move/click/scroll/drag in physical screen pixels. `desktop_clipboard` (medium): read/write; credentials never written. `desktop_process_stop` (medium): exact pid/image name; protected processes refused.
- `desktop_input_enabled` (default true) master switch for injection tools; turning off leaves reading/capture/file access working.

### 9.3 Screen awareness / active-window awareness / context awareness

- `desktop_screen` (medium): primary-screen capture, requires `nico.screen_awareness=true` and gateway approval. `desktop_windows` (read-only): visible top-level windows via fixed `Get-Process` query. `desktop_elements` (read-only): UI Automation sidecar, <=150 controls, depth <=18, 1.2 s budget; never clicks/types/focuses; supports `--at x,y` hit test. `desktop_system` (read-only): OS/CPU/disk/screen info. `desktop_apps` (read-only): Start-menu scan + aliases. `desktop_processes` (read-only): pid/memory/window title. Screen awareness off by default; `nico ask --screen` requires opt-in + gateway.

### 9.4 Ctrl+Alt shortcut / notch interface / voice-chat interface

- `push_to_talk_hotkey = ctrl+alt+n` (see voice section). Notch/compact pill/expanded notch/voice-chat screen are UI surfaces (see UI section). Ctrl+Alt shortcut verified for push-to-talk (global hotkey live-verified).

### 9.5 Notifications / background services / startup services

- `channels/` + `tools/proactive_tools.py`; quiet hours. Background daemon + watchdog. Startup services via installer (not active on this host).

### 9.6 Resource consumption

- Resource monitor (`nico/resources.py`, `nico/model_select.py`) tracks CPU/RAM/disk. See performance section.

### 9.7 Which operations can actually execute on host OS

- Verified on this Windows host: system/window/process/app inspection, file search/read, screen capture (with approval), clipboard read/write, keyboard/mouse injection (unit-tested; clipboard live-tested), app indexing (142 apps), Notepad typing+save live test. Executable open refused in live approval test. Window focus attach+verify implemented after a real bug (typing missed target).

### 9.8 Unnecessary desktop components / duplicated processes / performance overhead

- `desktop_control.py` 49% coverage; live-verified by hand. UI Automation probe is a one-shot read-only sidecar (cannot act). No duplicate browser stack (browser guard wraps existing tools). Potential overhead: PowerShell sidecar per UIA query, PortAudio device enumeration. No unnecessary components identified beyond thin coverage.

---

## 10. Server and remote access audit

### 10.1 Server architecture

- FastAPI/Starlette/uvicorn (`server` extra, not installed in baseline). HTTP API, WebSocket, A2A, MCP. Binds `127.0.0.1:8000` by default. `check_bind_safety` exits when host not loopback and no key configured. `AuthMiddleware` on `/v1/*`, `/api/*`, `/metrics`, `/docs`, `/openapi.json`, `/redoc`.

### 10.2 Local hosting / backend server / API endpoints / port config

- `nico serve` runs daemon; `nico start/status/stop` manage it. Mobile server (`nico/mobile_web.py`) serves `/m/` from `http.server` (no FastAPI/uvicorn), loopback by default, pairing code required on `/v1/mobile/*`, cross-origin POSTs refused, no-store on API responses.

### 10.3 Network access / Tailscale integration / remote access

- `nico/remote.py`: `evaluate_bind` allows loopback always, Tailscale address when reported, LAN/wildcard only with explicit opt-in; ambiguous refused with reason. `tailscale_report` parses `tailscale status --json`; missing CLI -> `installed: False` with install hint (never assumes private network). `find_tailscale_ipv4`, `remote_tailscale_only`, `--tailscale`. Tailscale not installed on this host -> no live tailnet bind.

### 10.4 Phone / tablet connectivity / Safari / browser access

- Mobile PWA (`/m/`) installable, standalone display, manifest, service worker, icons. Same-origin API by default (`lib/api.ts` `getBase()` returns '' unless saved URL or `VITE_API_URL`). Phone access via pairing code -> per-device token (P0-1/P0-2). HTTPS mobile transport opt-in (`nico/tls.py`, real TLS `/healthz` round-trip). Safari not specifically tested. Tablet: same PWA, no dedicated layout evidenced.

### 10.5 Authentication

- Single API key (`OPENJARVIS_API_KEY`) for owner. Pairing code + per-device tokens for mobile. Device tokens: `nico_...` stored as SHA-256 digests, `last_seen`, per-device revoke, expiry (30 days default), renewal (`POST /v1/mobile/renew`). Pairing code expires (60 min default). Pairing lockout: 8 failures in 5 min. Owner key unchanged and separate; device token rejected where owner key required.

### 10.6 Domain configuration / Vercel integration / reverse proxy / HTTPS

- No Vercel integration in this repo (it's local-first). Reverse proxy not applicable. HTTPS: `nico/tls.py` wired into mobile server only (TLS 1.2 floor); FastAPI backend serves plain HTTP (TLS on backend missing). Custom domains not supported.

### 10.7 Persistence

- SQLite on host. Backup/restore as above. No cloud persistence.

### 10.8 Server startup / shutdown / crash recovery / logs

- Daemon start/stop, watchdog with restart budget (survives watchdog restart), journal-backed budget. Verified live: killed daemon restarted in 20 s. Logs: `serve --log-file`; wrapped supervisor appends with `>>` (D9: no rotation). `log_rotation.py` exists but not wired into wrapper.

### 10.9 Security

- Non-loopback bind requires key; WebSocket auth via Header Bearer or `openjarvis.key.b64url.` subprotocol checked before accept. CORS not used as auth; literal "*" stripped from origins. Admin/docs endpoints gated. See security section.

### 10.10 Can the laptop function as NICO's personal cloud server?

- Partially. It can serve locally and over Tailscale/LAN with explicit opt-in and a key. But: no TLS on FastAPI backend, no credential expiry for owner key, no Web Push, no duplicate chat suppression, no reattach to in-flight turn, no client retry/backoff, no second-machine verification. Tailscale not installed here. So: local/personal server yes; "personal cloud" with remote robustness not yet.

---

## 11. UI and UX audit

### 11.1 Interfaces and screens

- Main desktop interface (Tauri desktop app in `frontend/` + `desktop/`).
- Notch / compact pill / expanded notch / voice-chat screen (UI surfaces; screenshots present at root: `nico-ui-*.png`).
- Settings / model configuration (frontend).
- Notifications.
- Chat interface.
- Browser interface (web).
- Mobile and tablet interfaces: PWA at `/m/` (installable), React PWA in `frontend/`.

### 11.2 Functional vs decorative controls

- Not exhaustively audited in this pass. The feature matrix and full audit note UI inconsistencies and responsiveness problems as known gaps but do not enumerate per-control. Mobile `/m/` client verified in real browser (22/22 checks): enrollment, pairing, token storage, reload persistence, approvals, new conversation, status, disconnect, revocation, renewal, expiry, no uncaught exceptions, no secret leakage.

### 11.3 Broken interactions / missing navigation / inconsistencies

- `mobile_web.py` served client had a pre-existing JS parse bug (`}.join('\n')` with single backslash producing raw newline in JS string) that prevented the whole client from running; fixed in P0-1 and guarded by `test_app_script_escapes_the_newlines_it_joins`. Both `_JS` and `_SW` now pass `node --check`.
- Dashboard health section was silently empty (`report.ok()` vs `report.to_dict()`) — fixed.
- Window focus ignored failure causing typing to miss target — fixed (attach to input queue, verify foreground handle).
- Frontend React PWA not rebuilt in this workspace (`frontend/node_modules` absent); uses owner API key, not device tokens; not part of mobile change.

### 11.4 Responsiveness problems

- Not measured. PWA manifest with standalone display, 192/512 icons. Workbox denylist for `/v1/`, `/api/`, `/health`, `/dashboard`. No explicit responsive-breakpoint audit recorded.

### 11.5 Unnecessary visual elements / missing interfaces

- Native iOS/Android apps: not implemented (out of scope; PWA + WhatsApp only). Telephony/SMS: not implemented. Marketplace checkout: not implemented (provider limitation).

### 11.6 Comparison with intended NICO design

- Where docs/requirements exist, the implementation follows the specified layering (NICO on OpenJarvis, no second engine). The notch/voice-chat UI exists in screenshots but no automated UI test covers it. No pixel-level verification performed in this audit (per scope: no screenshots unless asked).

---

## 12. Testing and code quality

### 12.1 Test inventory

- Total test files: 803. Collected test cases: ~11,161 (full audit measurement). NICO tests collected: 1,263.
- Nine audited suites latest: **5,963 passed, 126 skipped, 5 deselected, 0 failed** (2026-11-22, 1,001.67 s). `tests/core`: 328 passed / 2 skipped / 0 failed. `tests/memory`: 260 passed / 9 skipped.
- `tests/nico` alone: 1,263 collected (historical runs: 904 passed/4 skipped at 2026-11-20; 1,139 passed/4 skipped at 2026-11-21).

### 12.2 Passing / failing / skipped

- NICO subset: 0 failures in all measured runs. Skips are environment-gated (POSIX file modes on Windows, symlink privileges, optional memory backends, Ollama nomic-embed-text, Rust surface gaps now closed).
- Non-NICO suite on Windows: ~121 failed / 9,798 passed / 306 skipped (CI marker filter, 6 workers). Classes: Rust extension missing (~45), POSIX-only assumptions on Windows (~25), stale/environment-shaped expectations (~50). None in `nico/` or importing it.
- `ruff check src/ tests/`: All checks passed. `ruff format --check`: 1,584 files already formatted.

### 12.3 Test coverage

- NICO layer: 80% statement coverage (8,220 stmts) measured earlier.
- Weak spots: `voice_session.py` 0% (later integration test added), `dashboard.py` 31%, `desktop_control.py` 49%, `power.py` 65%, `cli.py` 65%. Everything else 74-100%.

### 12.4 Known regressions

- 10 regressions found and fixed during development (documented in test report): missing helpers in `nico/github.py`, single-object serialization in `tools/github.py`, existing GitHub tests asserted closed tool set, `FakeHA` lacked `is_connected`, 64-bit clipboard ctypes bug, PowerShell line-length app-index risk, dashboard health silently empty, window focus ignored failure, watchdog re-issued start while booting, watchdog restarted on configured port not watched port.
- Pre-existing cross-suite isolation defect: running `tests/core` + `tests/server` in one process yields 5 failures that pass in isolation; not caused by NICO changes.

### 12.5 Dependency conflicts / deprecated dependencies

- `pyproject.toml` requires Python `>=3.11,<3.14`. Build backend hatchling + hatch-vcs. 22 required deps, 57 optional extras.
- `server` extra (`fastapi`, `starlette`, `uvicorn`, `pydantic`) was not installed in baseline environment -> collection failures. Environment limitation, not code defect.
- Rust extension optional: built locally only; end users without Rust toolchain hit `ModuleNotFoundError: openjarvis_rust` (~45 memory/integration/cli failures). Now built in `.venv` on this host.
- Optional memory backends (`faiss`, `colbert-ai`, `sentence-transformers`) not installed -> 9 skips.

### 12.6 Duplicate implementations / dead code / technical debt

- No duplicate orchestration engine or tool registry introduced (by design). NICO layer is policy over foundation.
- `dist/` of WhatsApp bridge git-ignored (build output).
- Audit log no retention by default (retention code exists, opt-in).
- 39 tools without `required_capabilities` (RBAC precision gap).
- 6 tools without explicit `TOOL_RISK` (MEDIUM fallback).
- RBAC off by default, no security profile set.
- `shell=True` appears twice in production (`tools/shell_exec.py` HIGH risk; `security/subprocess_sandbox.py` nosec). No `verify=False` or `check_hostname=False`.
- Server log grows without rotation in supervised wrapper (D9).

### 12.7 Logging and observability

- Merkle-chained audit log (`security/audit.py`) records every gateway decision. `nico audit status/held-back/archives` provide diagnostics. Health checks typed (ok/warn/fail/skipped). Doctor command. Server logs to file. No centralized metrics/tracing beyond foundation telemetry.

### 12.8 Tests run during this audit

- `pytest tests/nico -q --collect-only`: 1,263 tests collected.
- `pytest tests/core -q --collect-only`: 330 tests collected.
- `pytest tests/security -q --collect-only`: 1,002 tests collected.
- No test execution performed in this audit (read-only; existing measured results cited). No modifications made.

---

## 13. Performance and resource optimization

### 13.1 CPU / RAM / disk / startup

- Not benchmarked in this audit. Foundation evals treat energy/FLOPs/latency/cost as first-class constraints. NICO layer adds: PortAudio enumeration, PowerShell sidecar per UIA query, PortAudio device list, watchdog polling. No measured overhead numbers recorded for NICO specifically.
- Model fit guard estimates memory needs; `gemma4:12b` needs 9.6 GB vs 9.4 GB available (refused). `qwen2.5:3b` fits (1.8 GB).

### 13.2 Background processes / idle consumption

- Daemon + watchdog + WhatsApp bridge (if connected) + Ollama (external). Idle Ollama holds loaded model in VRAM. WhatsApp bridge heartbeat every ~30 s. Audit pruning once/day. No multi-day soak data.

### 13.3 Voice processing overhead / model loading overhead / browser overhead / desktop overhead

- Not measured. Kokoro TTS and faster-whisper STT run locally. Browser overhead: Playwright Chromium per session. Desktop: UIA sidecar per query.

### 13.4 Unnecessary services

- No unnecessary services identified. Each subsystem is opt-in or gated.

### 13.5 Lightweight OS feasibility

- Assessed feasibility only (no recommendation to change OS). The codebase uses PowerShell for Windows automation, `msvcrt`/`RegisterHotKey` for hotkeys, DPAPI for backups, Windows ACLs for file permissions, `taskkill` for process trees, WMI for battery. A non-Windows OS would require reimplementing all Windows-specific desktop automation, hotkeys, ACLs, backup encryption (DPAPI) and process termination. Linux/macOS would lose the Windows desktop layer entirely; only the foundation (Python, Ollama) is portable. Feasible for the foundation, but the NICO Windows-desktop value proposition would not transfer. No change recommended.

---

## 14. Security and privacy assessment

### 14.1 API key storage / secrets management

- Provider keys in `credentials.toml` / token files with `0600` POSIX / real DACL on Windows (verified: only current user SID, no broad principals). `restrict_permissions` used on writes including corrupt-backup. No tracked `.env` at repo root. Secrets never echoed in exceptions. `security/` provides guardrails, PII/secret scanners, taint tracking, injection scanner.

### 14.2 Authentication / user permissions / session management

- Owner API key for backend. Pairing code + per-device tokens for mobile (expiry, renewal, revocation). Gateway approvals with TTL, single-use, intent binding, confirmation codes for critical. RBAC opt-in (`rbac_enforce`), no security profile set by default (`nico doctor` flags). `SecurityEvent` now carries `actor_type`/`actor_id`/`device_id`/`surface` in hashed chain (P0-3).

### 14.3 Network exposure

- Server binds `127.0.0.1:8000`. Non-loopback requires key (`check_bind_safety`). Mobile server loopback by default; LAN/Tailscale require explicit opt-in + `evaluate_bind`. `0.0.0.0` appears only in detection code/docs/mobile exposure check. SSRF guards on browser. Tailscale detection honest (missing CLI = not installed).

### 14.4 Tailscale access / server security

- Bind policy tested. Tailscale not installed on this host -> no live tailnet. TLS on mobile server only; FastAPI backend plain HTTP (gap).

### 14.5 Database security

- SQLite files with restrictive permissions. Backup authenticated (AEAD/DPAPI). Restore verifies hashes, refuses traversal, refuses overwrite without force.

### 14.6 WhatsApp session security

- Auth dir lock with atomic creation, owner-only, cross-process ownership, reclaim only on dead owner/pid reuse. Status file contains no credentials/QR/text/numbers. QR payload 60 s lifetime, never persisted. Group messages denied by default; empty allow-list denies all.

### 14.7 Browser security

- URL scheme restriction, no embedded credentials, SSRF on initial/final/subresource, DNS rebinding protection (only blocks cached), downloads disabled+cancelled, form action validation, file upload refusal, password field requires `allow_secret`, screenshot path policy, injection fencing (all browser tools `is_local=False`).

### 14.8 File access permissions

- `desktop_file_*` restricted to `security.allowed_dirs`; sensitive files skipped; executables/scripts/shortcuts refused for open. Protected paths escalate to critical. Delete requires opt-in + confirm.

### 14.9 Sensitive data handling

- Memory privacy guard (regex + Luhn) on all write paths; untrusted facts quarantined and never recalled. Credentials never written to memory. Audit params carry masked recipient + message digest, never number/text. QR payload never persisted. Device tokens digest-only, never in lists/logs/URLs/errors.

### 14.10 Risk classification

- Critical: (1) uninstalled/unsupervised host; (2) non-NICO suite red hiding regressions; (3) POSIX shell termination unverified at runtime; (4) TLS missing on FastAPI backend (remote exposure); (5) no Web Push/offline notification gap is Medium not Critical.
- High: native extension not packaged; RBAC off by default without documented decision; 6 tools missing explicit risk tier (MEDIUM fallback is safe but imprecise); audit retention off by default; no duplicate chat suppression / reattach to in-flight turn.
- Medium: thin test coverage on voice_session/dashboard/desktop_control; no client retry/backoff; no credential expiry for owner key; no cookie/profile persistence in browser; no CAPTCHA/login automation.
- Low: documentation/numbering mismatches; no soak/cold-boot data; no second-machine verification.

(No actual secrets, tokens or credentials are included in this report.)

---

## 15. Installation and deployment assessment

### 15.1 Installation scripts / build process / dependencies

- `pyproject.toml`: hatchling + hatch-vcs, Python `>=3.11,<3.14`, 22 required deps, 57 optional extras. `uv sync --extra dev` for dev. `nico/installer.py` + `deploy/windows/nico-install.ps1`.
- Installer tests: 46 tests; live status, dry-run, apply/config+shim, shim execution, uninstall (state kept), purge, PowerShell `-DryRun`. Real logon-task registration left to user; clean-machine install untested.

### 15.2 Runtime / OS requirements

- Windows for full NICO desktop value (PowerShell, DPAPI, ACLs, RegisterHotKey, WMI). Foundation portable to Linux/macOS with Ollama. Python 3.11-3.13. Node.js 22+ for WhatsApp bridge. Rust toolchain only for building extension (optional).

### 15.3 Environment configuration / model installation / API configuration

- `config.toml` with `[nico]`. Model install via Ollama (`ollama pull`). API keys via `jarvis connect` / env. No single automated end-to-end install verified on a clean machine.

### 15.4 Server setup / desktop installation / startup automation / service management / recovery

- Daemon + watchdog. Logon task + Startup entry via installer (not active here). Recovery verified live (killed daemon restarted in 20 s). Backup/restore verified (AES + DPAPI).

### 15.5 Updates

- `nico install {status,apply,uninstall,update}`. Update path exists; not live-verified on this host beyond status.

### 15.6 Can NICO be installed via single automated process?

- The code and installer exist and are tested, but **not verified on a clean machine**. On this host `ready: no` (4 missing items). Rust extension not packaged. WhatsApp bridge `dist/` is build output (must be compiled). So: not currently proven as a single automated clean install.

### 15.7 Blockers to clean installation

1. `[nico]` not enabled by default; manual profile activation.
2. No `nico` shim registered on this host.
3. No logon task / Startup entry (real registration left to user).
4. Watchdog not running.
5. Rust extension not packaged for end users (optional but affects memory performance).
6. WhatsApp bridge requires Node.js 22+ and a build step (`npm run build`).
7. External accounts/keys must be configured manually (Google/GitHub/HA/shopping/Amazon).
8. Tailscale must be installed separately for remote access.
9. Ollama + model download separate (installer handles uv/venv/Ollama/starter model per README, but NICO-specific config not).

---

## 16. Dependency map

### 16.1 Feature dependencies

```
Identity/Profile (P01) -> all NICO features (profile gates local_only, gateway)
Permission Gateway (P02) -> every tool dispatch (agents, server, scheduler, planner, mobile, desktop, browser, google, github, whatsapp, home, shopping)
Memory (P03) -> agents context, mobile history, summaries
Voice (P04) -> requires speech backends, gateway (text_to_speech), model
Model lifecycle (P05) -> agents (_ensure_nico_model), model_select, resources
Desktop (P06) -> gateway, allowed_dirs, screen_awareness opt-in
Browser (P07) -> gateway, browser_guard, Playwright
Google (P08) -> connectors OAuth, gateway, injection fencing
GitHub (P09) -> connectors token, gateway, injection fencing
WhatsApp (P10) -> Baileys bridge, gateway, notifier, mobile chat bridge
Home/Shopping (P11) -> connectors, gateway
Scheduler/Autonomy (P12) -> gateway, notifier, quiet hours, task store
Mobile (P13) -> gateway, agent, mobile_web, pairing, device tokens
Remote/Backup (P14) -> bind policy, device registry, backup format
Installer (P15) -> profile, watchdog, shim
Planner -> gateway, ToolExecutor, model (decompose)
RBAC -> gateway, capabilities
Audit retention -> audit log, scheduler tick
Multi-device tokens -> remote DeviceRegistry, mobile_web
```

### 16.2 Incomplete integrations

- Google/GitHub/WhatsApp/Home Assistant/shopping: policy + tools + tests offline; live account/instance required.
- WhatsApp voice notes: code + tests; account required.
- HA automation CRUD: code + tests; hardware required.
- Shopping price watch: code + tests; provider keys required.
- UPS shutdown: code + tests; UPS hardware required.
- Tailscale remote: code + tests; Tailscale client/tailnet required.
- PWA on phone: code + tests; physical device required.
- Browser downloads/uploads: code + tests; no user-approved save flow (downloads blocked by design).

### 16.3 Shared infrastructure

- SQLite state store, audit log, gateway, ToolExecutor, config, agent runtime, memory fact store, scheduler, speech backends, Playwright.

### 16.4 Architectural bottlenecks

- Single local SQLite + single process owner (no horizontal scaling; by design for personal use).
- `ToolExecutor` as sole dispatch path: any tool not routed through it bypasses gateway (mitigated by bypass tests).
- Windows-only desktop layer limits portability.
- Rust extension optional -> performance variance.
- No Web Push / offline notification to phone (WhatsApp only).
- No duplicate chat suppression / reattach to in-flight turn on mobile.

### 16.5 Features blocked by missing services

- Live verification of Google/GitHub/WhatsApp/HA/shopping blocked by accounts/instances/keys.
- Remote tailnet access blocked by Tailscale not installed.
- Phone install blocked by physical device.
- UPS shutdown blocked by UPS hardware.
- Cold boot/soak blocked by reboot window.

### 16.6 Features that cannot work until another component completed

- Mobile approvals require gateway (done) + mobile web (done) -> working.
- WhatsApp notifications require assistant-role account linked (blocked by linking).
- Briefing delivery via WhatsApp requires linked account.
- Task planning agent steps require agent runner injection (done in CLI).
- Remote device tokens require pairing (done).
- Audit retention diagnostics require audit log (done) but default off.

### 16.7 Duplicate systems to consolidate

- None requiring consolidation. `nico` and `jarvis` share one Click group (intentional). Mobile web and WhatsApp chat share `NicoMobileChat`. Permission gateway covers all dispatch paths.

### 16.8 Critical path for completing NICO

1. Install/supervise this host (D1, D2) -> enables real usage.
2. Close test gaps on live surfaces (D3, D4, D5) -> honest green suite.
3. External account verification (Google, GitHub, WhatsApp) -> moves Partial -> Working.
4. Hardware verification (HA, shopping keys, UPS, Tailscale, phone, mic) -> moves remaining Partial.
5. Mobile robustness (duplicate chat suppression, reattach, retry/backoff, TLS on backend, Web Push) -> multi-device readiness.
6. POSIX verification in CI -> honest cross-platform claim.
7. Native extension packaging -> performance consistency.

---

## 17. Bugs and technical debt

### 17.1 Defects (from full audit, ranked)

| ID | Finding | Evidence | Impact | Suggestion |
|---|---|---|---|---|
| D1 | Two commands disagree on enabled state | `install status` -> `[nico] disabled`; `health` -> "NICO profile enabled" | Operator cannot tell if config valid | Derive both from same predicate; verify on clean install |
| D2 | Host not installed | `install status` -> `ready: no` (4 missing) | No boot-time start/supervision | Run `nico install apply --startup` or document dev checkout |
| D3 | `voice_session.py` 0% coverage (now integration test) | Coverage run | Voice E2E rests on manual testing | Keep integration test; add real mic path |
| D4 | `dashboard.py` 31%, `desktop_control.py` 49% | Coverage run | Live surfaces least unit-tested | Cover snapshot assembly + input helpers |
| D5 | 6 tools missing `TOOL_RISK`, 39 without capabilities | Registry + gateway dump | Silent MEDIUM fallback; RBAC doesn't constrain them | Add explicit entries + "every tool has a tier" test |
| D6 | RBAC off, no security profile | `doctor` warning, `permissions rules` empty | Enforcement opt-in | Document default or flip for `personal` |
| D7 | Non-NICO suite fails on Windows | 121 failed / 9,798 passed / 306 skipped | "Green suite" false outside `tests/nico` | POSIX skips, optionalise Rust, refresh stale expectations |
| D8 | `openjarvis_rust` not packaged for users | `ModuleNotFoundError` (baseline) | Rust paths fall back/fail | Build in venv or make consumers degrade explicitly |
| D9 | Wrapped `serve` log grows without rotation | `installer.py:701-702` appends with `>>`; `RotatingFileHandler` only in `cli/log_config.py` | `server.log` grows forever | Rotate in wrapper or route through logging config |
| D10 | Audit log no retention by default | `audit_retention_days=0` keeps all | Unbounded growth | Document/enable retention default |
| D11 | Phase numbering differs roadmap vs progress | Roadmap 16 `## Phase` sections; progress table 20 rows | Reader can't map phase to status row | Cross-reference table (exists) or renumber |

### 17.2 Technical debt items

- Audit retention off by default; pruning code exists but opt-in.
- 39 tools lack `required_capabilities`.
- 6 tools lack explicit `TOOL_RISK`.
- RBAC off by default, undocumented decision.
- `voice_session` real mic path unverified.
- `dashboard` snapshot assembly thinly tested.
- `desktop_control` thinly tested.
- No POSIX runtime verification of shell termination.
- No soak/cold-boot/power-loss data.
- Phase numbering mismatch (documentation).
- `frontend/` not rebuilt in this workspace; mobile client uses device tokens now but React PWA still uses owner key.
- No Web Push; offline notification only via WhatsApp.
- No duplicate chat suppression / reattach to in-flight turn on mobile.
- No client retry/backoff in shared API client.
- No TLS on FastAPI backend.
- No credential expiry for owner API key.
- Browser: no cookie/profile persistence; downloads blocked (by design); no CAPTCHA/login automation.
- Voice: no barge-in; no streaming partial TTS; second audio device untested.
- Native iOS/Android not implemented (out of scope).
- Marketplace checkout not implemented (provider limitation).
- Telephony/SMS not implemented (no provider).

### 17.3 Known pre-existing (not NICO) failures

- Rust extension missing (now built locally).
- POSIX file modes on Windows.
- `os.setsid` missing.
- Stale capability expectations.
- Benchmark throughput `0.0 > 0`.
- `torch`-present assumption in learning tests.
- Loop-guard timing, notarization preflight, Pearl converter `NoneType`.

---

## 18. Missing functionality

### 18.1 Not implemented (planned/out of scope)

- Native iOS/Android apps (requirement is PWA + WhatsApp only).
- Marketplace order placement (no checkout API; cart plan stops at review).
- Telephony/SMS fallback (no compliant provider selected/authorized).
- Cloud model providers as default (existing, off by default by design).
- Remote browser viewer / control from mobile (no dedicated surface).
- Cookie/profile persistence in browser.
- CAPTCHA/login automation in browser.
- User-approved download save flow (downloads blocked by design).
- Web Push notifications to phone.
- Duplicate chat suppression on mobile.
- Reattach to in-flight turn on mobile.
- Client retry/backoff in shared API client.
- TLS on FastAPI backend.
- Owner API key expiry/renewal.
- Voice barge-in / streaming partial TTS.
- Second audio device config.
- Real microphone-driven recording exercise.
- Cold boot / power-loss recovery / multi-hour soak.
- Declining a checkpoint by hand, Ctrl+C cancellation, agent steps in a plan (interactive).
- Live Ollama embeddings (this build answers 501).

### 18.2 Blocked by external dependencies

- Gmail/Calendar/Drive/Tasks live writes (Google OAuth consent).
- GitHub branches/commits/PRs/reviews (token + disposable repo).
- WhatsApp send/receive + voice notes (linked phone).
- Home Assistant automation apply (reachable instance + token).
- Shopping prices/cart (Amazon PA-API or Flipkart credentials).
- UPS shutdown, external SSD backup (UPS + disk).
- Tailscale remote path (Tailscale client/tailnet).
- PWA install on phone (physical device).
- Cold boot, power-loss recovery, multi-hour soak (reboot/soak window).
- Physical push-to-talk key press starting a recording (microphone use).
- Declining a checkpoint by hand, Ctrl+C cancellation, agent steps in a plan (interactive input / managed runtime).
- Ollama embeddings backend (this Ollama build answers 501 for `/api/embed`).

### 18.3 Not verified (no evidence)

- POSIX shell termination at runtime (compiled/linted only).
- Clean-machine install.
- Native extension packaging for end users.
- Multi-day daemon soak.
- Second Windows account / machine.
- Network filesystem atomicity for audit archives.
- Second human reviewer.

---

## 19. Completion percentage

### 19.1 Methodology

Completion is measured by meaningful functionality with weights by importance, not by file/function/commit/UI counts. Categories: Implemented, Verified, Partially implemented, Missing, Planned. Confidence stated.

Weights (approximate, by subsystem importance):
- Permission gateway & security: 15%
- Local model lifecycle & AI orchestration: 12%
- Memory & personalisation: 8%
- Voice system: 8%
- Desktop automation: 8%
- Browser & research: 6%
- Mobile access: 6%
- Remote access & backup: 6%
- WhatsApp: 6%
- Scheduler & autonomy: 5%
- Google/GitHub/Home/Shopping integrations: 5%
- Installer/deployment: 4%
- Health/diagnostics: 3%
- UI/UX: 4%
- Testing/quality infrastructure: 4%

### 19.2 Overall completion

- **Implemented functionality (code exists):** ~92% of scoped NICO features have code.
- **Verified functionality (tested or live-verified):** ~78% of scoped features (NICO subset tests green; external/hardware paths unverified).
- **Partially implemented:** ~12% (Google, GitHub, WhatsApp, HA, shopping, mobile robustness, voice interruption, browser session mgmt).
- **Missing:** ~6% (native mobile apps, marketplace checkout, telephony/SMS, Web Push, duplicate chat suppression, reattach, TLS backend, owner key expiry, barge-in, etc.).
- **Planned:** included in missing.

**Overall completion estimate: ~70%** (weighted by importance and verification). Confidence: medium-high for local surfaces (well tested), low for external/hardware surfaces (unverified). Do not inflate: external-account and hardware paths are explicitly unverified.

### 19.3 Completion by major subsystem

| Subsystem | Implemented | Verified | Partial | Missing | Est. % |
|---|---|---|---|---|---|
| Permission gateway & security | 100% | 95% | 5% | 0% | 95% |
| Local model lifecycle & AI orchestration | 100% | 90% | 10% | 0% | 90% |
| Memory & personalisation | 100% | 95% | 5% | 0% | 95% |
| Voice system | 95% | 70% | 25% | 5% | 75% |
| Desktop automation (Windows) | 100% | 85% | 15% | 0% | 85% |
| Browser & research | 95% | 80% | 15% | 5% | 80% |
| Mobile access | 95% | 85% | 10% | 5% | 85% |
| Remote access & backup | 100% | 90% | 10% | 0% | 90% |
| WhatsApp | 90% | 40% | 50% | 10% | 50% |
| Scheduler & autonomy | 100% | 90% | 10% | 0% | 90% |
| Google/GitHub/HA/Shopping integrations | 90% | 30% | 60% | 10% | 45% |
| Installer/deployment | 95% | 60% | 30% | 10% | 65% |
| Health/diagnostics | 100% | 95% | 5% | 0% | 95% |
| UI/UX | 85% | 40% | 40% | 20% | 55% |
| Testing/quality infrastructure | 95% | 90% | 5% | 5% | 90% |

### 19.4 Explanation of calculation

- Implemented = code exists for the feature.
- Verified = executed test or live command behind it.
- Partial = important parts missing or unverified.
- Missing = no code.
- Weights reflect importance to a personal AI assistant (gateway/security and memory highest; UI lowest because core value is local automation).
- External-account/hardware paths counted as Partial (code exists, not verified), which lowers WhatsApp/integrations/voice/installer/UI percentages.
- Confidence: medium-high for local surfaces (well tested); low for external/hardware surfaces.

### 19.5 Do not inflate

- The NICO subset tests are green, but the non-NICO suite is red on Windows and several live surfaces are unverified. The 70% overall reflects that external/hardware paths are real gaps, not just missing tests.

---

## 20. Prioritized master roadmap

### PHASE 1 — Critical fixes
- D1: unify enabled-state predicate; verify on clean install.
- D2: decide install posture (apply or document dev checkout).
- D7: add POSIX skips + optionalise Rust extension so Windows run is honest.
- D8: package or explicitly optionalise native extension for end users.
- D5: explicit `TOOL_RISK` entries + "every tool has a tier" test; capabilities for 39 tools.
- D9: rotate supervised server log.
- D10: enable/document audit-retention default.
- D6: document or flip RBAC default + security profile.
- D11: align phase numbering.

### PHASE 2 — Core infrastructure
- Build/verify Rust extension packaging.
- POSIX shell termination runtime verification in CI.
- Voice session real mic path + barge-in + streaming partial TTS.
- Dashboard snapshot tests; desktop_control input helper tests.
- TLS on FastAPI backend.
- Owner API key expiry/renewal.
- Client retry/backoff in shared API client.

### PHASE 3 — Communication
- Link a WhatsApp account; verify send/receive/voice notes/reminders end-to-end.
- WhatsApp duplicate chat suppression + reattach to in-flight turn.
- Web Push notifications to phone.
- Briefing delivery via WhatsApp (account required).
- HA automation CRUD live verification (hardware).
- Shopping price watch live (keys).

### PHASE 4 — Browser and automation
- Browser cookie/profile persistence (if needed).
- User-approved download save flow (currently blocked by design).
- CAPTCHA/login automation (if in scope).
- Remote browser viewer/control from mobile.
- Google/GitHub live verification (accounts).
- Desktop automation: live click/type into windows (currently unit-tested only).

### PHASE 5 — User experience
- Notch/voice-chat UI automated tests.
- Responsive breakpoint audit for PWA.
- Native mobile (out of scope; confirm).
- Settings/model config UI verification.
- Mobile device list/revoke in app UI (currently CLI only).

### PHASE 6 — Performance and deployment
- Lightweight OS feasibility assessment deeper (no OS change).
- Resource optimization measurements.
- Automated clean-machine install verification.
- Multi-day soak / cold boot / power-loss recovery tests.
- Second-machine / second-account verification.

### Task format (example for PHASE 1 items)

Each task should include: Priority, Description, Dependencies, Expected result, Relevant files, Verification method. (See `docs/NICO_IMPLEMENTATION_ROADMAP.md` for the full task list.)

---

## 21. Recommended immediate next steps

1. **Decide install posture** (D1, D2): run `nico install apply --startup` to make this host a real installation, or document it as a dev checkout. Re-verify `install status` and `health` agree.
2. **Honest test suite** (D7, D8): add POSIX skips, optionalise Rust extension, refresh stale expectations; build extension in CI.
3. **Close risk-tier gaps** (D5): explicit entries for 6 tools + capabilities for 39 tools + "every tool has a tier" test.
4. **Close live-surface test gaps** (D3, D4): voice_session real mic path, dashboard snapshots, desktop_control input helpers.
5. **Verify external paths** as accounts/keys/hardware become available: Google, GitHub, WhatsApp, HA, shopping, Tailscale, phone, mic, UPS.
6. **Mobile robustness**: duplicate chat suppression, reattach, retry/backoff, TLS on backend, Web Push.
7. **Documentation**: align phase numbering; state RBAC default decision; enable audit-retention default; rotate server log.

---

## 22. Verification and process report

### Completed audit sections

All 22 sections (1-22) of this document were investigated and written. Evidence drawn from: repository tree, `docs/NICO_*.md` (architecture, feature matrix, full audit, test report, baseline audit, implementation progress, roadmap, requirements traceability, security audit, desktop audit, live verification, acceptance), source modules listed, git log/status, and collected test counts (1,263 NICO; 330 core; 1,002 security). No files were modified.

### Incomplete audit sections

- No section is entirely incomplete, but several contain "unverified" items explicitly listed (external accounts, hardware, POSIX runtime, soak, second machine). These are documented as gaps, not invented results.
- UI/UX audit (section 11) is less granular than code-level sections because no per-control automated UI tests exist and no screenshots were taken (per scope: screenshots only when requested).

### Running processes

- None started by this audit. (No dev servers, tests or builds launched; read-only.)

### Failed commands

- None. The only command-level issue: an earlier heredoc attempt was truncated due to length; resolved by chunked file writes. No command failed in the final process.

### Blocked investigations

- Live verification of external-account/hardware paths (Google, GitHub, WhatsApp, HA, shopping, Tailscale, phone, mic, UPS) — blocked by missing accounts/hardware/keys, as documented.
- POSIX shell termination runtime — blocked by no POSIX host (WSL/container absent).
- Clean-machine install — blocked by not being a clean machine.
- Rust extension packaging for end users — blocked by not building a distributable (only `.venv` editable install).

### Tests executed and their results

- No tests executed during this audit (read-only). Cited measured results: NICO subset 1,263 collected; nine audited suites 5,963 passed / 126 skipped / 5 deselected / 0 failed; `tests/core` 328 passed / 2 skipped / 0 failed; `tests/memory` 260 passed / 9 skipped; `ruff check` and `ruff format --check` clean. Non-NICO suite ~121 failed / 9,798 passed / 306 skipped on Windows.

### Location of the master audit document

- `C:\Users\yatin\Pictures\OpenJarvis-main\NICO_MASTER_TECHNICAL_AUDIT.md` (assembled from `audit_chunk_*.md`).

---

### Concise terminal summary

**NICO is a policy/identity layer over OpenJarvis, not a second app.** 37 NICO modules (~18k lines), 140 registered tools, 22 agents, 66 CLI commands. NICO subset is well-tested and green: 1,263 NICO tests collected, latest full run 5,963 passed / 126 skipped / 0 failed across 9 suites; ruff clean. Live-verified on this Windows host: local Ollama inference, semantic memory, global hotkey, desktop control, crash recovery, mobile PWA backend, TLS round trip, provider repair, task planning. **Not installed on this host** (`ready: no`: no `[nico]` enabled, no shim, no logon task, no watchdog). **Non-NICO suite red on Windows** (~121 failed, mostly Rust/POSIX/stale). External-account and hardware paths (Google, GitHub, WhatsApp, HA, shopping, Tailscale, phone, mic, UPS) are unverified. Estimated overall completion ~70% (local surfaces 85-95%, external/hardware ~45-50%). Master report: `NICO_MASTER_TECHNICAL_AUDIT.md`.

## 23. Audit remediation tracker (implementation passes)

Three audit items were implemented and verified after the read-only audit. Each
one is recorded here with the evidence that exists, and with what was not
verified, so the tracker is not mistaken for a claim of live testing.

### Audit Fix 1 — HTTPS/TLS for remote access
- `ServerConfig.tls_cert_file` / `tls_key_file`, `nico/tls.py`,
  `serve --tls-cert-file/--tls-key-file`, refusal of plaintext beyond
  loopback, honest URL scheme, `nico remote tls` guidance.
- Verified: TLS tests in `tests/nico/test_tls.py` and a live HTTPS round trip
  against a local Uvicorn listener (certificate validated, anonymous request
  rejected, API key accepted).

### Audit Fix 2 — Tailscale connectivity and remote server access
- `serve --tailscale` / `--allow-network`, `TailnetBindWatcher` (address
  changes stop the listener so a supervisor rebinds), certificate SAN warning,
  MagicDNS URL printout, `nico remote diagnose [--probe]`,
  `resolve_api_key(config)`.
- Verified: `tests/nico/test_remote.py` + `tests/nico/test_tls.py` →
  147 passed, 1 skipped (the skip is a Windows POSIX-mode test).
- **Not verified:** live tailnet connectivity — `tailscale` is not installed on
  this host, so no real device-over-Tailscale request was made.

### Audit Fix 3 — Multi-device reliability
- `server/multidevice.py`: `ConversationStore` (one server-side copy, a
  monotonic per-conversation sequence, idempotent create by client key and
  append by client message id), `TaskRegistry` + `TaskRunner` (run-once
  pending→running claim, owner/status/result, execution in a server thread),
  `MultiDeviceState`.
- `server/multidevice_routes.py`: `/v1/conversations`,
  `/v1/conversations/{id}/messages?since=<seq>`, `/v1/tasks`,
  `/v1/tasks/{id}`, with the requesting device recorded on each message/task.
- `server/auth_middleware.py`: a device token from `DeviceRegistry` is an
  alternative credential to the shared API key, `request.state.device_id`
  names the caller, and revoked/expired tokens are refused.
- `server/ws_bridge.py`: every agent event carries a `seq`, a bounded history
  is kept, and `/v1/agents/events?since=<seq>` replays what a reconnecting
  client missed without duplicating it.
- `nico/client_sync.py`: `Outbox` holds outgoing messages while the server is
  away, `CentralClient.sync` replays them in order, and `mode` reports
  `central` versus `local-fallback` so a fallback is never presented as
  central intelligence.
- Verified: `tests/nico/test_multidevice.py` → 24 passed, covering shared
  history, concurrent devices, ordering, duplicate prevention, reconnect
  catch-up, queued replay, restart recovery, device isolation, revocation,
  expiry, task continuity, simultaneous task requests and event replay.
- **Not verified:** a real phone, the secondary Windows laptop, or a real
  network interruption; all of it ran in process against temporary databases.

### Audit Fix 3 — integration and code review
- `server/routes.py`: `/v1/chat/completions` now uses that same
  `ConversationStore`. The last user turn is stored once under its client
  message id, the assistant reply is stored once, and a retried request
  returns the recorded response instead of generating a second answer (so
  its tool calls do not run twice). Streaming is wrapped, not replaced: the
  handler's own bytes are forwarded and the data frames are only read to
  record the reply.
- `server/models.py`: three optional request fields (`conversation_id`,
  `conversation_key`, `client_message_id`). A plain OpenAI client sends
  none of them and stores nothing, so the previous surface is unchanged.
- `nico/client_sync.py` + `frontend/src/lib/chat-sync.ts`: the desktop
  client half — a durable outbox, ordered replay, and an explicit
  `central` / `local-fallback` mode. A queued message is never answered
  locally and is dropped from the history later requests send.
- `core/paths.py` / `server/multidevice.py` / `cli/serve.py`: the shared
  database and the client outbox resolve under NICO's configured data
  directory at call time, and a relative `multi_device_db_file` is resolved
  against it rather than the current directory.
- Defects found by the review and fixed: a revoked device could keep an
  open event socket (`/v1/agents/events` now re-checks the device before
  every send); an evicted replay window was silently short (`replay_gap`);
  `CentralClient.sync` could overtake a stalled message; a task accepted
  just before a restart was never started (`resume_pending`).
- Verified: `tests/nico/test_multidevice.py` → 43 passed (was 24);
  `tests/nico` + `tests/server` → 1,832 passed, 4 skipped, 1 failed (the
  pre-existing doctor check below); frontend `npx tsc -b` exit 0 and
  `npm test` → 26 files / 134 tests passed (8 of them the new
  `chat-sync.test.ts`, run against the module the desktop app imports); ruff
  clean on all changed Python files.
- **Not verified:** no phone or second laptop was connected, and the
  desktop UI was not clicked through on screen — the Sync badge and the
  queued-replay path are covered by typecheck and the Python tests, not by
  a live desktop session. "Exactly once" is **not** claimed: the server
  guarantees one execution *claim* per request id and best-effort recovery
  after a crash, not exactly-once side effects.

### Known unrelated failure
- `tests/nico/test_doctor_nico.py::test_tool_security_checks_pass` fails with
  `1/141 tools have no declaration / Missing: desktop_elements`. It is a tool
  capability declaration issue outside these three audit items and was already
  failing before them.

## 24. Audit Fix 4 — Windows removal and Linux server compatibility

The read-only inventory was produced first; nothing was edited before it. Each
finding is classified as **server blocker**, **shared-code portability issue**,
**desktop-client-specific**, **optional deployment tooling** or **harmless
platform-specific implementation**.

### What the inventory found

The server path was already largely portable: `cli/serve.py`,
`server/daemon.py`, `server/multidevice.py`, `nico/runtime.py`, `nico/tls.py`
and `nico/remote.py` contain no Windows branch, and no module under
`src/openjarvis` imports `winreg`, `msvcrt`, `winsound`, `_winapi` or pywin32 at
module scope — an invariant now enforced by
`tests/nico/test_linux_portability.py`. Windows code that remains is confined
to the desktop client and to guarded per-platform branches:

| Area | Files | Classification |
|---|---|---|
| Desktop control, UIA sidecar | `nico/desktop.py`, `nico/desktop_control.py`, `nico/uia.py` | desktop-client-specific |
| PowerShell WMI/UIA probe, `winreg` PATH, logon task | `tools/desktop.py`, `nico/installer.py` | desktop-client-specific / optional deployment tooling |
| DPAPI backup encryption | `nico/backup.py` | shared-code portability (passphrase fallback) |
| `taskkill` tree kill, `CREATE_NO_WINDOW` | `core/utils.py`, `security/subprocess_sandbox.py`, `nico/recovery.py`, `cli/daemon_cmd.py` | harmless (each has a POSIX branch: `SIGTERM`→`SIGKILL`, `start_new_session`) |
| File locks (`msvcrt` / `fcntl`) | `memory/store.py`, `security/audit.py` | harmless (guarded) |
| Win32 job objects | `channels/bridge_ownership.py` | harmless (guarded) |
| `cmd.exe` for `npm.cmd` | `channels/whatsapp_baileys.py` | harmless (`os.name == "nt"` only) |
| GUI, screen capture | `cli/gui_cmd.py`, `cli/_screen.py` | desktop-client-specific |

No genuine **server blocker** was found: `jarvis serve`, TLS loading, Tailscale
discovery, device auth, shared conversations, SQLite and the scheduler have no
Windows dependency. Six real gaps were found and fixed:

1. `backup_schedule._drive_info` decided "external drive" from Windows drive
   letters (`E:`–`H:`) inside shared code, so a Linux `/media` or `/mnt` backup
   disk was reported as fixed storage.
2. `run_scheduled` ignored `NICO_BACKUP_PASSPHRASE`; only the CLI resolved it,
   leaving every non-Windows scheduled backup without a cipher.
3. The no-passphrase backup error advised "omit the passphrase to use Windows
   DPAPI" when running on Linux.
4. `nico install --startup` wrote an XDG autostart entry on a headless host and
   reported success, although no session exists to run it.
5. The systemd unit used the default umask (0644 SQLite databases, logs, keys),
   ordered after `network.target` instead of `network-online.target` (a
   Tailscale bind can start before the address exists), and had neither a
   restart limit nor a graceful-stop timeout.
6. Two scheduled-backup tests only passed on Windows because DPAPI was the
   silent fallback; on any other host `_seal` raises before writing.

### Changes

- `src/openjarvis/nico/backup_schedule.py`: platform-aware
  `_is_external_mount` (`removable` mount option, Windows drive letters, POSIX
  `/media` `/run/media` `/mnt` `/Volumes`), and `run_scheduled` resolves the
  passphrase from `NICO_BACKUP_PASSPHRASE`/file.
- `src/openjarvis/nico/backup.py`: `_is_windows()` seam; the missing-cipher and
  missing-passphrase messages now name `NICO_BACKUP_PASSPHRASE`,
  `--passphrase-file` and the service environment file on non-Windows hosts.
- `src/openjarvis/nico/installer.py`: `_graphical_session()`, so autostart is
  skipped with an actionable reason on a headless host and the doctor says the
  same instead of "not managed on this platform".
- `deploy/systemd/openjarvis.service`: `UMask=0077`,
  `PYTHONUNBUFFERED=1`, `After=/Wants=network-online.target`,
  `StartLimitIntervalSec`/`StartLimitBurst`, `TimeoutStopSec=20`, and a comment
  naming `NICO_BACKUP_PASSPHRASE` in the environment file.
- `docs/deployment/systemd.md`: the reference block and tables now match the
  shipped unit (they had drifted), plus a headless NICO section
  (`--tailscale`, TLS certificate paths, `security-signing`, WhatsApp Node.js,
  headless Chromium, backup passphrase).
- `docs/getting-started/linux.md`: headless-server install note.
- `tests/nico/test_linux_portability.py` (new): module-scope Windows-import
  scan over all of `src/openjarvis`, unit-file assertions, XDG/OPENJARVIS_HOME
  resolution, POSIX backup passphrase requirement, both branches of external-
  mount detection, and the headless-vs-graphical installer behaviour.
- `tests/nico/test_power_backup_schedule.py`, `tests/nico/test_installer.py`:
  no longer rely on DPAPI or on an implicit display.

### Verification

- `pytest tests/nico tests/install -q` → **1 failed, 1,456 passed, 47 skipped**
  (3:49). The failure is the pre-existing
  `test_doctor_nico.py::test_tool_security_checks_pass`
  (`Missing: desktop_elements`), unrelated to this pass.
- New and updated modules alone → 35 passed.
- `ruff check` + `ruff format --check` clean on every changed Python file.
- **Not verified:** no Linux host, container or VM was available, so nothing
  here is a claim of real Linux execution. The POSIX branches were exercised by
  passing the platform explicitly and by patching the Windows/DOS seam; the
  systemd unit was checked structurally, not started by systemd; `mkdocs` is not
  installed on this host, so the edited docs were reviewed but not built. The
  repository's Ubuntu CI job (`test`, Python 3.11/3.12) is the real Linux
  executor and was not triggered from here. The Windows desktop client was not
  re-run as a GUI; its code paths were not modified.

## 25. Audit Fix 4 — independent verification round

Scope: verify the six Audit Fix 4 changes only. Audit Fix 5 was not started.
Host: Windows 11, Git Bash, repo `.venv` (Python 3.11). There is no Linux
host, container, VM or systemd on this machine, so every Linux statement in
this section is a code/structural review, never Linux execution.

### 1. Test results (exact commands and results)

| Command | Result |
|---|---|
| `pytest tests/server tests/core -q` | **831 passed, 2 skipped** (151.7 s) |
| `pytest tests/cli tests/deploy tests/deployment -q` | **6 failed, 900 passed, 4 skipped** (168.4 s) |
| `pytest tests/nico/test_linux_portability.py -q` (after the unit fix in §4) | **24 passed** (3.6 s) |
| `pytest tests/nico tests/install -q` (previous round; files unchanged since) | 1 failed, 1,456 passed, 47 skipped — pre-existing `test_doctor_nico.py::test_tool_security_checks_pass` (`Missing: desktop_elements`) |

The six failures are all in `tests/deploy` / `tests/deployment`; `tests/cli`
is green. None is caused by Audit Fix 4:

1. `test_render_selects_cloud_engine_through_the_serve_cli` — the test runs a
   `#!/bin/sh` file with `subprocess.run`; on Windows that is
   `OSError: [WinError 193] %1 is not a valid Win32 application`.
   macOS/Linux test, environment-bound.
2. `test_docker_and_compose_command_overrides_remain_jarvis_subcommands` — a
   genuine stale expectation, but from the **earlier** TLS pass: the Dockerfile
   `CMD` gained `--allow-network --allow-insecure-plaintext` and the test still
   asserts the old list. It would also fail on Ubuntu CI. Not edited here
   because it belongs to a different audit fix ("do not modify unrelated code
   merely to make tests pass"); the one-line update is follow-up 4 below.
3. `test_desktop_notarization_preflight.py` (2 cases) — macOS-only test; it
   runs `bash` on Windows and decodes the script output with the cp1252
   default (`UnicodeDecodeError`), not a product defect.
4. `test_quickstart_installs_web_search_dependencies` — `Path.read_text()`
   with the Windows cp1252 default over `scripts/install` (non-ASCII bytes);
   POSIX-only test.
5. `test_sdist_omits_desktop_binaries_and_rebuilds_runtime_wheel` — Windows
   `path.relative_to()` returns `dist\\bridge.js` while the wheel stores
   `dist/bridge.js`; pre-existing (the `whatsapp_baileys_bridge`
   force-include is context in HEAD) and green on Ubuntu. `uv` is present, so
   the test ran instead of skipping.

### 2. Independently untested suites now covered

`tests/server`, `tests/core`, `tests/cli`, `tests/deploy` and
`tests/deployment` were never run during Fixes 1–4; server and core are now
green, and every deploy/deployment failure is explained above. `tests/nico`,
`tests/install` and the new portability tests stay green (one pre-existing
doctor failure unchanged).

### 3. Code review of the six changes

1. **External-mount detection** (`backup_schedule.py`) — branch order is
   correct (`removable` first, then Windows drive letters verbatim, then the
   POSIX mount prefixes), both branches are testable through the `windows`
   argument, and `is_external` only feeds informational
   `nico backup status` (no write decision depends on it). False positives (an
   internal disk mounted under `/mnt`, a mounted disk image under `/Volumes`)
   only mislabel `external=yes`.
2. **`NICO_BACKUP_PASSPHRASE` in scheduled backups** — resolved after the
   "not due"/directory checks, so a disabled schedule reads nothing;
   `--passphrase-file` still wins because the CLI resolves it first and passes
   the string. Windows behaviour changes only when the variable is set: it now
   encrypts with AES-GCM instead of DPAPI. The `cipher` field is recorded in
   every archive, so old DPAPI archives still restore and new ones restore on
   any platform that has `cryptography`; a Windows owner who loses the
   variable loses the archives written with it, as with any passphrase backup.
3. **Linux-accurate encryption errors** (`_is_windows()` seam) — no behaviour
   change on Windows, macOS or Linux; messages now name
   `NICO_BACKUP_PASSPHRASE`, `--passphrase-file`, the `security-signing`
   extra and the service environment file. Residual wording issue: the
   installer's `encryption` remedy still says "or use Windows DPAPI" on Linux
   (cosmetic, follow-up 5).
4. **Headless `nico install --startup`** — a headless POSIX host now reports
   `skipped` with the systemd/launchd pointer instead of writing an XDG entry
   that can never run; a graphical Linux session still gets the entry. macOS
   (also `platform="posix"`, no `DISPLAY`) is now treated as headless: the old
   entry could not run there either, but the reason text is inaccurate for a
   GUI macOS session (follow-up 6).
5. **systemd unit** — reviewed directive by directive: `StartLimit*` in
   `[Unit]`, `After`/`Wants=network-online.target`, `TimeoutStopSec=20`,
   `Environment=PYTHONUNBUFFERED=1`, unprefixed `EnvironmentFile` (intentional
   fail-closed), `UMask=0077` matching the 0600 writes in `backup.py` and
   NICO's POSIX permission checks. One defect found and fixed (§4).
6. **Backup tests** — setting `NICO_BACKUP_PASSPHRASE` makes the archive
   tests platform-neutral, and `test_installer.py` sets `DISPLAY` so the POSIX
   assertion still covers writing the entry; no assertion was weakened and no
   product code was bent to satisfy a test.

### 4. Defect found in this pass and fixed

`ProtectSystem=strict` mounts `/run` read-only, but the `tailscale` CLI is an
external process (`shutil.which("tailscale")`, `tailscale status --json`) that
talks to tailscaled over `/run/tailscale/tailscaled.sock`. Under the shipped
unit the headless recipe recommended in §24 (`serve --tailscale`) could not
read the tailnet address. Fixed with `ReadWritePaths=-/run/tailscale` in
`deploy/systemd/openjarvis.service` (the `-` prefix ignores the path on hosts
without Tailscale) and matching lines in `docs/deployment/systemd.md`. Not a
new feature: it makes the documented Audit Fix 4 recipe work as written.

### 5. Cross-platform architecture findings

`os.name` and `windll` sites in `src/openjarvis` are either behind an
explicit branch (`daemon_cmd`, `security/audit`, `security/file_utils`,
`memory/store` use `fcntl`/`msvcrt`; `core/config` and `core/utils` Windows
branches sit inside guarded functions) or inside Windows-only surfaces
(`voice`, `desktop`, `desktop_control`, `uia`, `installer` `winreg`). No
module-scope Windows-only import exists anywhere (the new scan test enforces
it). No Linux-only assumption was added to shared code: `_is_windows()` and
`_is_external_mount` take explicit platform flags, `_graphical_session()` is
consulted only for POSIX, and the systemd unit is Linux-only. The Windows
desktop client is untouched.

### 6. Linux migration readiness

Ready in code and configuration: headless start (`--host 127.0.0.1` or
`--tailscale`, no display, no PowerShell); systemd unit ordering, lifecycle
and sandbox; TLS loading from `server.tls_cert_file`/`tls_key_file` (stdlib
`ssl`; `cryptography` only for generation/inspection); secrets in a root-owned
0600 env file; TLS/backup/pairing files owner-only; AES-256-GCM backups with
a mandatory passphrase on Linux; all state under `HOME`/XDG paths;
`journald` logging; `Restart=on-failure` with a restart budget and a bounded
stop. Not yet demonstrated: real Linux execution, a systemd start/stop cycle,
Playwright Chromium under `NoNewPrivileges=true` (Ubuntu 24.04 AppArmor
restricts unprivileged user namespaces), and the docs build (`mkdocs` is not
installed here).

### 7. Remaining blockers and follow-ups

**Must fix before migration**

1. Run the full suites on Linux (existing Ubuntu CI job or a container): the
   macOS/Windows-bound failures above and any real POSIX failure are only
   visible there. This is the overall blocker for "Linux compatible".
2. Verify Playwright Chromium starts inside the hardened unit on Ubuntu 24.04
   (`NoNewPrivileges`, AppArmor userns policy); if it cannot, add the needed
   directive deliberately rather than weakening the sandbox wholesale.

**Should fix before migration**

3. No systemd timer (or documented cron entry) invokes
   `nico backup schedule` on Linux, so scheduled backups never run by
   themselves; ship an `openjarvis-backup.timer` pair or document one.
4. Update the stale deploy test expectation for the Dockerfile `CMD`
   (`--allow-network --allow-insecure-plaintext`) so the suite is green on
   Linux CI.
5. The installer `encryption` remedy still suggests Windows DPAPI on Linux.

**Can fix after migration / optional**

6. macOS `_graphical_session()` wording ("headless session" on a GUI macOS
   host) and the XDG-only startup path for macOS (launchd is the right
   mechanism there).
7. `ReadWritePaths=/opt/openjarvis` also leaves the code directory writable;
   split code read-only from state writable when convenient.
8. `_open` always derives with n=16384/r=8/p=1 and ignores the stored `kdf`
   parameters; fine while version 1 is the only format.
9. Re-check the read-only WAL snapshot (`mode=ro`) against a live server
   database on Linux, where `-shm` may be unreadable.

### 8. Verification limits

No Linux host, systemd, browser or `mkdocs` was available. No real Linux
execution, systemd start, Chromium launch or docs build was performed; the
Windows desktop client was not re-run as a GUI. The changes remain
uncommitted on `feature/nico-complete-remediation`.
## 26. Audit Fix 4 finalization — Linux verification, backup timer, review

Scope: close the four follow-ups of §25 and stop. Audit Fix 5 was not
started, and no Linux was installed on the development host.

### 1. Docker/render command correction (Phase 1)

Finding: the earlier TLS hardening made `jarvis serve` refuse a wildcard
plaintext bind, so `render.yaml` and two Docker-doc examples could no longer
start (the Dockerfile `CMD` had the flags, they did not), and
`tests/deploy` still asserted the old `CMD`.

Changes:
- `render.yaml`: `dockerCommand` carries `--allow-network
  --allow-insecure-plaintext` (Render terminates TLS at its proxy; the
  container binds `0.0.0.0`), with a comment saying why.
- `docs/deployment/docker.md`: both `CMD` snippets and both
  `docker run ... serve --host 0.0.0.0` examples carry the flags, plus a
  paragraph on dropping the plaintext opt-in once a certificate is mounted.
- `tests/deploy/test_render_blueprint.py`: the stale `CMD` expectation
  matches the shipped list; the Render expectation includes both flags and
  asserts they parse as true; every server image (`Dockerfile`,
  `Dockerfile.gpu`, `Dockerfile.gpu.rocm`) is parametrized and must keep
  both flags exactly once (removing one fails the test); the compose files
  must not override `command`/`entrypoint` (which would bypass the flags).
- `_run_fake_jarvis` now uses a Python stand-in instead of a `#!/bin/sh`
  script, so the exec-form check runs on Windows too; no assertion was
  weakened.
- The three server Dockerfiles already carried the flags (unchanged);
  `Dockerfile.sandbox` is not a server entrypoint.
- Result: `pytest tests/deploy tests/install -q` → 123 passed, 43 skipped.

### 2. Linux environment used (Phase 2)

None on this machine: `wsl.exe --list` → "The Windows Subsystem for Linux
is not installed"; `docker`/`podman` → "command not found"; no VM. Installing
WSL would modify the host operating system, which the brief forbids, so no
real Linux execution occurred and none is claimed. A reproducible Ubuntu job
was added instead: `.github/workflows/linux-server.yml` (ubuntu-24.04)
installs `--extra dev --extra server --extra security-signing`, runs
`tests/nico tests/install tests/server tests/core tests/cli tests/deploy
tests/deployment`, verifies all three units with `systemd-analyze verify`,
starts `openjarvis-backup.service` under the runner's systemd and asserts
the executed argv is exactly `backup schedule`, enables the timer and checks
`systemctl list-timers`, then runs the backup, TLS and Tailscale suites. If
the runner has no systemd init it emits a `::warning::` and skips only the
systemd start — visibly, never silently.

### 3. Exact test commands and results (this host)

| Command | Result |
|---|---|
| `pytest tests/nico -q` | **1 failed, 1362 passed, 5 skipped** (215.2 s) |
| `pytest tests/deploy tests/install -q` | **123 passed, 43 skipped** (76.9 s) |
| `pytest tests/cli -q` | **828 passed, 4 skipped** (130.2 s) |
| focused (`test_render_blueprint`, `test_backup_timer_units`, `test_power_backup_schedule`, `test_backup`, `test_installer`, `test_linux_portability`) | **131 passed, 2 skipped** (17.0 s) |
| earlier round: `pytest tests/server tests/core -q` | 831 passed, 2 skipped |
| earlier round: `pytest tests/deploy tests/deployment -q` | 4 failed (notary ×2, packaging ×2), environment-bound |

The single failure is the pre-existing `test_doctor_nico.py::
test_tool_security_checks_pass` (missing tool declarations), unchanged by
this pass. The four `tests/deployment` failures are the macOS-only notary
preflight and the Windows cp1252/path-separator packaging tests from §25;
nothing there changed. `ruff check` and `ruff format --check` are clean on
every changed Python file.

### 4. Actual systemd results

None here: Windows has no systemd. The units were checked structurally by
`tests/nico/test_backup_timer_units.py` and are executed by the Ubuntu job
above. No systemd start is claimed.

### 5. Chromium verification

Not executed: no Linux, no Playwright Chromium under the hardened unit. The
Ubuntu job runs the browser suites, but Playwright Chromium under
`NoNewPrivileges`/AppArmor on Ubuntu 24.04 remains a must-check before
migration.

### 6. Backup timer implementation (Phase 3)

- `deploy/systemd/openjarvis-backup.service`: `Type=oneshot`; runs
  `/opt/openjarvis/.venv/bin/jarvis backup schedule` (the existing
  scheduler — no second engine, no `--force`); `User=openjarvis` and
  `Environment=HOME` matching the server unit; `EnvironmentFile=
  /etc/openjarvis/env` (passphrase from `NICO_BACKUP_PASSPHRASE`, never a
  command-line argument); `SyslogIdentifier=openjarvis-backup`;
  `UMask=0077`; `ProtectSystem=full` so an SSD under
  `/media`/`/run/media`/`/mnt`/`/home` stays writable;
  `ReadWritePaths=/opt/openjarvis`; `PrivateTmp=true`;
  `NoNewPrivileges=true`.
- `deploy/systemd/openjarvis-backup.timer`: `OnCalendar=*:0/15`,
  `Persistent=true`, `RandomizedDelaySec=2min`, `AccuracySec=1min`,
  `Unit=openjarvis-backup.service`, `WantedBy=timers.target`. It defines no
  cadence: `nico.backup_interval_hours` stays authoritative and the
  scheduler writes nothing when not due. systemd never runs a `oneshot` unit
  concurrently, so timer runs cannot overlap; a simultaneous manual
  `jarvis backup schedule` can add one extra archive (never overwrite one:
  `destination_for` picks a unique name) — an optional follow-up below.
- `docs/deployment/systemd.md`: new "Scheduled Backups" section (install,
  enable, status, manual run, configuration, guarantees, restore) and a
  pointer in the headless install note; `docs/getting-started/linux.md`
  points at the timer.
- Tests (`tests/nico/test_backup_timer_units.py` and two in
  `tests/nico/test_power_backup_schedule.py`): scheduler reuse, no
  `--force`, no passphrase argument, env file and umask, timer persistence
  and no second cadence, 15-minute granularity, `ProtectSystem=full`, a
  0600 archive on POSIX, a week of downtime writing exactly one archive
  and then waiting, and a missing passphrase raising before any archive
  exists.

### 7. Error-message corrections (Phase 4)

- `installer.py`: the `encryption` remedy is platform-aware — Windows keeps
  "or omit the passphrase to use Windows DPAPI"; Linux says the
  `security-signing` extra is the only option and names the exact command.
- `backup.py`: restoring a DPAPI archive off Windows now also says to
  restore it on that Windows machine or re-create it with
  `NICO_BACKUP_PASSPHRASE` for a portable archive.
- Regression tests assert the Linux remedy does not advise "use Windows
  DPAPI" and that the Windows remedy still does.

### 8. Code review findings (Phase 5)

- Confirmed: TLS/Tailscale/multi-device behavior; Windows desktop client
  untouched; AES-GCM restores on any platform, DPAPI archives only on the
  writing Windows user; 0600 archives and no secret in argv or logs; timer
  overlap and catch-up; `backup schedule` exit codes (0 when not due, 1 on
  failure).
- Fixed in this pass: the Render/Docker command regressions and the stale
  test; the Linux DPAPI remedy; the POSIX-only exec-form test: the
  Tailscale socket allowance in the server unit (§25).
- Not fixed, reported: the Windows E–H drive-letter heuristic for
  removable media (pre-existing); no process lock against a manual
  `backup schedule` running beside the timer; the timer's 15-minute
  granularity means an interval below 0.25 h is honoured within that
  window, not exactly.

### 9. Remaining Linux migration blockers

1. **No Linux execution was possible on this host.** The new Ubuntu job is
   the executor; until it runs, "Linux compatible" is not proven.
2. Chromium under `NoNewPrivileges`/AppArmor on Ubuntu 24.04 is unverified.
3. `mkdocs` is absent here, so the new documentation was not built.

### 10. Prioritized follow-ups

**Must fix before migration**: run the Ubuntu job (it is the evidence);
resolve the Chromium sandbox result.
**Should fix before migration**: a process lock so a manual
`backup schedule` cannot run beside the timer; Windows removable-media
detection beyond drive letters E–H; build the docs in CI (`docs.yml`).
**Can fix after migration**: split `/opt/openjarvis` code read-only from
writable state; honour stored scrypt parameters; re-check the read-only WAL
snapshot on Linux.
**Optional**: show the effective timer interval in `nico backup status`.

Resource/dependency notes: the Ubuntu job needs no new Python package (the
extras are already declared) and about 10 minutes of runner time; a
Playwright Chromium install would add roughly 150 MB and no Python
dependency; systemd ≥ 230 is needed for `StartLimitIntervalSec`.

### 11. Verification limits

No Linux, systemd, Chromium or `mkdocs` execution; no real timer run; the
Ubuntu job was written, not executed. All changes remain uncommitted on
`feature/nico-complete-remediation`.
## 27. Audit Fix 4 finalization — service installation, review, Chromium

Scope: install and remove the units without a command list in the docs,
review the deployment, answer the Chromium sandbox question with a real check,
and assess Linux migration readiness. Audit Fix 5 was not started, and no
Linux was installed on the development host.

### 1. Service installation (Phase 1)

`src/openjarvis/nico/systemd_services.py` is the deployment step the units
never had. `SystemdServices.install` creates the `openjarvis` system user
(home `/opt/openjarvis`, `--no-create-home`, `/usr/sbin/nologin`) only when
missing; creates `/opt/openjarvis` (0755, root); root-owns the checkout and
`.venv` and drops group/other write; creates `.openjarvis` (0700, owned by
the service user); creates `/etc/openjarvis/env` 0600 with a generated
`OPENJARVIS_API_KEY` only when the file is absent (`O_EXCL`, so a file that
appears mid-install is kept); reports a missing `NICO_BACKUP_PASSPHRASE`
without generating one; copies the three units (0644, CRLF normalised to LF);
`daemon-reload`; enables the server and the timer.

`uninstall` runs `systemctl disable --now` on the server and the timer,
stops a running oneshot backup, deletes the three unit files and their
`enable` symlinks, reloads the daemon, and reports exactly what it keeps.
`control`/`status` cover start, stop, restart and per-unit status.
`src/openjarvis/cli/systemd_cmd.py` exposes `jarvis systemd
install|status|uninstall|start|stop|restart`; both changing commands refuse
without `--yes` and print the exact steps with `--dry-run`.

### 2. Removal preserves data, verified by tests

`test_uninstall_keeps_the_environment_and_every_piece_of_data` writes
`.openjarvis/nico.db` and `.openjarvis/config.toml`, runs `uninstall`, and
asserts the units are gone, the env file is byte-identical, the database is
byte-identical, the config survives and the install root still exists; it
also asserts no `userdel` and no `rm -r` was issued.
`test_uninstall_removes_the_enable_symlinks` covers the
`multi-user.target.wants` link.

### 3. Independent code review (Phase 2)

Answers to the questions in the brief:

1. **Can the service user modify executable application files?** Yes, before
   this pass: `ProtectSystem=strict` + `ReadWritePaths=/opt/openjarvis`
   left the checkout and `.venv` writable, so a compromised server could
   persist by rewriting `jarvis` or a dependency. Fixed at the file-system
   layer rather than by removing a state path: `install` makes the checkout
   and `.venv` root:root and `go-w` (the service user is neither owner nor
   group member), and `.openjarvis` remains the one writable place.
2. **Can another user read API keys or backup passphrases?**
   `/etc/openjarvis` is 0755 and `env` is 0600 root; `systemd` reads
   `EnvironmentFile=` as PID 1, not as the service, so the server does not
   need to read it. The units pass no secret in `ExecStart`, and the
   installer never echoes the key it writes.
3. **Can the backup timer run with insufficient permissions?** It runs as
   `openjarvis` with `ProtectSystem=full`, which keeps `/media`,
   `/run/media`, `/mnt` and home directories writable for
   `nico.backup_dir`; `.openjarvis` (where the state lives) is writable
   under `full`. The passphrase comes from the env file, not the argv.
4. **Can the service start before Tailscale is ready?** Yes, it could:
   `After=network-online.target` says nothing about `tailscaled`, and
   `StartLimitBurst=5` means five late starts leave the unit failed for
   good. Fixed with `After=network-online.target tailscaled.service`:
   ordering only, so a host without Tailscale is unaffected (an `After=` on
   a missing unit is a no-op).
5. **Can Chromium run without weakening systemd security?** Unverified —
   see below; no restriction was changed to make it start.

Documentation defect fixed: the guide cloned into
`/opt/openjarvis/OpenJarvis` but every unit path assumes `/opt/openjarvis`,
and created the venv before the clone (which would make the clone fail).
The guide now clones into `/opt/openjarvis` after `useradd
--create-home`, and `uv sync` creates `.venv`.

### 4. Actual Chromium results (Phase 3)

**Not executed.** This host has no Linux, no systemd, no WSL and no
container runtime, and installing WSL would modify the host OS; launching
Chromium under `NoNewPrivileges`/`ProtectSystem=strict` here would prove
nothing. No security restriction was relaxed to make a simulated run pass.
`scripts/linux/chromium_sandbox_check.py` performs the real test (launch,
page load, script evaluation, close, never `--no-sandbox`) and the
`chromium-sandbox` job in `.github/workflows/linux-server.yml` runs it
through `systemd-run` with `NoNewPrivileges=yes`, `ProtectSystem=strict`,
`PrivateTmp=yes` and `UMask=0077`. `ProtectHome` is read-only rather than
true there only because the runner's checkout lives under `/home`; that does
not affect the browser sandbox. The result is unknown until that job runs.

### 5. Ubuntu CI workflow results (Phase 4)

**Not executed.** The workflow needs a GitHub Actions runner: it triggers on
`pull_request` (changed paths) and `workflow_dispatch`, and this pass was
not pushed or dispatched, because pushing is not authorized here. No
Windows simulation was substituted. The `chromium-sandbox` job was added to
the same workflow, so one run answers both the server-path and the Chromium
questions.

### 6. Exact test commands and results

| Command | Result |
|---|---|
| `pytest tests/nico/test_systemd_services.py tests/nico/test_backup_timer_units.py tests/nico/test_linux_portability.py tests/deploy -q --tb=short` | 79 passed, 2 skipped (9.18 s) |
| `pytest tests/cli -q` (new top-level command group registers) | 828 passed, 4 skipped (117.58 s) |
| `ruff check src/openjarvis/nico/systemd_services.py src/openjarvis/cli/systemd_cmd.py tests/nico/test_systemd_services.py` | clean |
| `ruff format` on the same files | clean |

The two skips are the POSIX-only file-mode assertions (`os.name == "nt"`);
they run in the Ubuntu job. `tests/nico/test_power_backup_schedule.py`,
`tests/nico/test_backup.py` and the rest of `tests/nico` were not re-run
after the unit edit: the only unit change is an `After=` ordering line and
`test_server_unit_waits_for_tailscaled` covers it.

### 7. Security changes

- The checkout and `.venv` become root-owned and not group/other-writable,
  so the service user cannot modify the code it executes (data paths stay
  writable, so this does not require a security exception).
- `After=network-online.target tailscaled.service` removes a permanent
  startup failure when tailscaled starts late.
- Nothing was relaxed: `NoNewPrivileges`, `ProtectSystem`, `PrivateTmp`,
  `ProtectHome`, `UMask` and `Restrict*`/`LockPersonality` are unchanged.
  The Chromium test is designed to fail rather than to disable the sandbox.

### 8. Documentation changes

- `docs/deployment/systemd.md`: installation through `jarvis systemd
  install` with its exact effects; a manual-equivalent block; "Removing the
  Units" with the data it keeps; "Updating NICO" as root; corrected clone
  path; `After=` in the unit reference and its table row; start/stop note.
- `docs/getting-started/linux.md`: the systemd pointer names the command
  and says removal keeps user data.

### 9. Remaining migration blockers

1. **No Linux execution on this host** — the Ubuntu job is the evidence;
   until it runs, the install workflow and the units are structurally, not
   behaviourally, verified.
2. **Chromium under the service sandbox is unverified**; if it only starts
   with the sandbox disabled, the narrow fix is an AppArmor profile for the
   bundled Chromium (Ubuntu 24.04 restricts unprivileged user namespaces),
   not `--no-sandbox` or `NoNewPrivileges=false`.

### 10. Linux migration readiness verdict

**Must fix before migration:** run the Ubuntu job (both jobs); confirm
Chromium starts under the unit sandbox.
**Should fix before migration:** a process lock so a manual
`jarvis backup schedule` cannot run beside the timer; `mkdocs` build in CI;
Windows removable-media detection beyond E–H.
**Can fix after migration:** split `/opt/openjarvis` code read-only from
state with separate `ReadWritePaths` (now covered by file ownership);
honour stored scrypt parameters; re-check the read-only WAL snapshot.
**Optional:** show the effective timer interval in `jarvis backup status`.

Verdict: the server path is ready to *try* on a lightweight Linux machine
once the Ubuntu job passes; it is not yet proven, and Chromium is the one
open question. No OS migration was performed.

### 11. Verification limits

No Linux, systemd, Chromium, `mkdocs` or GitHub Actions run; no push. All
changes remain uncommitted on `feature/nico-complete-remediation`.
## 28. Audit Fix 5 — cross-platform backup, DPAPI and data recovery

Scope: make the backup/restore path trustworthy across Windows and Linux,
without changing the archive format or the scheduler. Audit Fix 6 was not
started.

### 1. Existing implementation found (Phase 1)

- `nico/backup.py`: ZIP payload (`manifest.json` + `files/…` with SHA-256 per
  entry), sealed whole with AES-256-GCM (scrypt, 16-byte salt, 12-byte nonce,
  AAD `nico-backup|1|aes-256-gcm`) or Windows DPAPI (user scope, entropy
  `nico-backup-v1`); `create_backup`, `verify_backup`, `restore_backup`,
  `inspect_backup`, `read_container`, `resolve_passphrase`.
- `nico/backup_schedule.py`: cadence in `config.toml`, create → verify →
  rotate, external-drive reporting.
- `cli/backup_cmd.py`: `create|inspect|verify|restore|status|schedule`.
- `deploy/systemd/openjarvis-backup.service` + `.timer`: oneshot, no overlap,
  passphrase via `EnvironmentFile`, `ProtectSystem=full`.
- Tests: `tests/nico/test_backup.py`, `test_power_backup_schedule.py`,
  `test_backup_timer_units.py`.

### 2. Actual defects found

1. **Stored scrypt parameters were ignored.** `_open` always derived with
   n=16384/r=8/p=1 while the container stores `kdf.n`. An archive written
   with other parameters could never be restored, and a hostile container
   could claim any parameters with no bound.
2. **Coverage was a fixed list of nine paths.** Conversation history
   (`sessions.db`, `nico_shared.db`), memory (`memory.db`,
   `memory_facts.jsonl`, `MEMORY.md`, `USER.md`), the task registry
   (`agents.db`), digests, roles (`nico_rbac.json`), automations
   (`operators/`), integration credentials (`credentials.toml`,
   `cloud-keys.env`, `.vault_key`) and the WhatsApp auth directory were not
   all copied, and every new state file was invisible to the backup.
3. **Restore was not transactional.** Files were replaced one by one and
   verified only afterwards: a failure on the second file left the first
   already replaced, and a failure between "move the old file aside" and
   "install the new one" could lose the old file entirely (found by a test
   written for this pass — see §4 failures).
4. **An empty archive "restored" nothing and reported success** (also found
   by a test): a truncated backup could look like a clean restore.
5. **Two concurrent backups could interleave** into one temporary name, and
   a manual `backup schedule` beside the timer could rotate twice.
6. Minor: a missing `kdf` block would raise instead of defaulting; a
   malformed salt/nonce length produced a cryptography error rather than a
   clear message.

### 3. Files changed

- `src/openjarvis/nico/backup.py`: stored scrypt parameters honoured with
  bounds; recursive state discovery with an explicit runtime denylist;
  per-file size cap; entry `kind`; version/duplicate/empty checks;
  transactional restore with rollback; random per-run temporary names.
- `src/openjarvis/nico/backup_schedule.py`: `exclusive()` lock for the
  backup directory (stale lock broken once after six hours).
- `src/openjarvis/cli/backup_cmd.py`: `create` names every skipped file.
- `tests/nico/test_backup_recovery.py`: new suite (KDF compatibility,
  coverage, transactional restore, DPAPI on Windows, migration, lock).
- `docs/deployment/backup-migration.md`: new migration/restore guide;
  `docs/deployment/systemd.md` links it and documents the lock.

### 4. Encryption and compatibility results

- New archives still write n=16384/r=8/p=1 (unchanged format); a test pins
  the exact `kdf` block so the format cannot drift silently.
- Reading honours the stored parameters (n=2048/r=4/p=2 archive restores),
  with bounds: n a power of two in [1024, 2^20], r ≤ 32, p ≤ 16 and an
  estimated 128·r·n·p ≤ 256 MB — enforced before deriving.
- Unknown KDF, malformed salt/nonce, empty ciphertext, tampered ciphertext
  and a wrong passphrase are refused with named errors; a failed open
  changes nothing on disk.
- Backward compatibility: existing v1 archives open (same AAD, same default
  parameters, missing `kdf` fields default).
- AES-256-GCM archives restore with the same code on Windows and Linux.
  DPAPI archives are created and restored **for real** on this Windows host
  (round-trip test) and refused off Windows with a message naming the
  limitation and the fix (re-create with `NICO_BACKUP_PASSPHRASE`).

### 5. Backup coverage

Included (anything persistent under the home): config, `MEMORY.md`,
`USER.md`, conversations (`sessions.db`, `nico_shared.db`), long-term
memory (`memory.db`, `memory_facts.jsonl`), approvals, audit log, task
registry (`agents.db`), scheduler, digests, RBAC, automations (`operators/`),
learned skills, device registry, mobile state, pairing and integration
secrets (`credentials.toml`, `cloud-keys.env`, `.vault_key`, WhatsApp auth).
Excluded (re-created or derived): `cache/`, `logs/`, `runtime/`,
`skill-cache/`, `backups/`, bridge `node_modules/`, `-wal`/`-shm` (copied
through SQLite's online backup API instead), `.pid`, `version-check.json`
and restore/backup temporaries. Files over 256 MB and symlinks are skipped:
the oversize skip is named in the report, the manifest and the CLI output;
symlinks are never followed (a link out of the home is not NICO state).

### 6. Restoration results

- Transactional: decrypt + hash-check everything first, stage and re-verify
  each file on disk, then replace, keeping the previous copy until the whole
  set landed and was read back; any failure rolls back.
- Tests prove: a commit failure on the second file leaves the old database
  and config intact and no temporary files; a corrupt archive, a wrong
  passphrase, a missing payload and a symlinked destination change nothing;
  a restored SQLite database passes `PRAGMA integrity_check`; credentials
  restore 0600 (POSIX); an empty archive is refused.
- A live server must be stopped before restoring (documented); `--force` is
  required only to replace existing state.

### 7. Security review findings

- Key storage: scrypt salt/nonce per archive, no key stored beside it; the
  vault key and credentials are inside the encrypted payload only.
- Passphrase: file or environment only, 12+ characters, never an argument,
  never logged or echoed; the migration guide reads it with `read -rs` and
  copies it owner-only.
- Permissions: archives and temp files 0600; restored files 0600 as created,
  not chmod'ed afterwards; env file stays root-only 0600.
- Temporary files: per-run random names, never reused between processes, and
  removed on failure; stale `.nico-restore` staged files are cleared on the
  next restore while `.nico-pre-restore` (the previous version) is kept.
- Path traversal: entry names are regex-validated, `..` and absolute names
  refused, the resolved destination must stay under the home, and a symlink
  at the destination or on its path is refused (tested).
- Logs: counts and paths only; no secret values, no passphrase.
- Deletion: rotation still respects `nico.backup_keep` and never deletes the
  newest archive; removal of units never deletes backups; no new deletion
  path was added.
- Concurrency: the directory lock replaces a race that could rotate twice.
- Nothing was weakened: no plaintext mode, no `--no-sandbox`-style bypass,
  no lowered passphrase minimum.

### 8. Exact test commands and results

| Command | Result |
|---|---|
| `pytest tests/nico/test_backup_recovery.py tests/nico/test_backup.py tests/nico/test_power_backup_schedule.py tests/nico/test_backup_timer_units.py tests/nico/test_linux_portability.py -q --tb=short` | 95 passed, 5 skipped (20.21 s) |
| `pytest tests/nico -q --tb=short` | 1412 passed, 9 skipped, **1 failed** (pre-existing `test_doctor_nico.py::test_tool_security_checks_pass`, `Missing: desktop_elements`), 247.11 s |
| `pytest tests/cli -q -k backup` | no test selected (832 deselected): the CLI backup commands are covered by `TestBackupCli` in `tests/nico/test_backup.py` |
| `ruff check` + `ruff format` on changed Python | clean |

The 5 skips are POSIX-mode and symlink-permission tests on Windows; they
run in the Ubuntu job. The new tests exposed two real restore defects
(rollback order, empty archive) that were fixed before the suite passed.

### 9. Linux verification limitations

No Linux runtime was available here: the restore into a "clean Linux home"
is a fresh directory with the same AES-256-GCM format, not a Linux
execution, and Linux file modes were only asserted on POSIX (skipped on
this host). `pytest tests/nico` in the Ubuntu job is the real executor; the
migration procedure is documented but was not performed on a Linux machine.
DPAPI was tested for real on Windows only, as designed.

### 10. Migration scenario

Demonstrated in `TestMigrationScenario::test_windows_backup_restores_into_a_clean_home`:
a Windows-style home (config, `USER.md`, `MEMORY.md`,
`memory_facts.jsonl`, `credentials.toml`, pairing file, `sessions.db`,
`memory.db`, `nico_devices.db`, `scheduler.db`) is backed up with a
passphrase, verified, and restored into a fresh home; conversations,
memory, configuration, identity, pairing, device registry, integration
credentials and scheduled tasks all match afterwards. Authentication and
integrations therefore survive the move; the Linux *runtime* step
(`jarvis health` after the restore) remains for the Ubuntu job.

Verdict: the backup format is stable and portable with a passphrase, the
restore is transactional and verified, and the procedure is documented. The
Linux-side execution and permissions remain unproven on this host.
---

## 29. Audit Fix 5 review — coverage contract, adversarial findings, Audit Fix 6 plan

Date: 2026-12-04. Branch: `feature/nico-complete-remediation` (changes uncommitted).

### 29.1 Part A — the backup coverage contract

The Audit Fix 5 walk covered every file under the NICO home except a
directory denylist, and that had two gaps: the denylist was evaluated on
*directories* (so a database a component stored under `cache/` was pruned
before its name could be seen), and nothing named the persistent components,
so a component added later was silently assumed to be runtime data.

Changes, all in `src/openjarvis/nico/backup.py`:

- `KNOWN_STATE` names 17 persistent components and their paths:
  configuration; identity (`SOUL.md`, `USER.md`, `MEMORY.md`, `personas/`,
  `prompts/`); memory (`memory.db`, `memory_facts.jsonl`, `memory/`);
  conversations (`sessions.db`, `nico_shared.db`, `nico_outbox.db`);
  approvals (`approvals.db`, `approvals_gateway.db`); agents; scheduler and
  `operators/`; devices and pairing; access control (`nico_rbac.json`);
  integrations (`credentials.toml`, `cloud-keys.env`, `.vault_key`,
  `connectors/`); skills and `learning/`; WhatsApp auth; recipes and
  templates; automation; diagnostics; connector state; power state.
- `PROTECTED_STATE_NAMES` (28 exact names) are never excluded at any depth,
  so a credential or database stays inside the encrypted archive wherever
  it lives.
- `state_paths` now prunes only application trees (`_RUNTIME_TREES`:
  `node_modules`, `.venv`, `venv`, `site-packages`, `__pycache__`). Runtime
  directories are still walked, names-only, and their files are excluded
  per file; the exclusion therefore cannot hide a protected name.
- `_classify` maps a path to its component; `coverage()` reports
  `components`, `unclassified` and `shadowed`; `_review_candidates` finds
  state-looking files (`*.db`, `*.sqlite`, `*.sqlite3`, `*.jsonl`, capped
  at 256) inside a runtime directory.
- `_build_payload`/`create_backup` now report `review` (copied but not in
  the contract) and `shadowed` (state-looking, not copied) in the report
  and in the manifest, and log a warning; `jarvis backup create` prints
  both lines.

Preserved unchanged: the runtime denylist, SQLite consistent snapshots,
symlinks never followed (`followlinks=False`, every candidate checked),
secrets only inside the encrypted payload, and rotation/deletion rules.

### 29.2 Part B — adversarial review: 2 verified defects fixed

1. **Silent omission of persistent state (Part A finding).** Directory-level
   pruning dropped `cache/<database>` entirely before the file rule ran;
   the backup contained `config.toml` only. Fixed by per-file exclusion
   plus protected names; proved by restoring a database from `cache/`.
2. **Unbounded / lying payload reads.** A manifest entry's declared `size`
   was never compared with the ZIP entry's, and each entry was read with a
   single `read()`, so a crafted archive could declare one byte and
   decompress far more (up to 512 MB per entry), and a restore holding all
   payloads could exhaust memory. Fixed with: declared size must equal the
   ZIP entry size; a per-entry limit before reading; a 1 MiB chunked read
   capped at the declared size; a cumulative declared-total bound
   (`MAX_PAYLOAD_BYTES`) checked before the first read; and ZIP/zlib/OS
   read errors mapped to `NicoBackupError`.

Reviewed and left as-is (with the reason it holds):

- scrypt: stored parameters are honoured but bounded (`n` power of two,
  `128·r·n·p` memory refused before allocation) — an archive made with
  other parameters still opens, a hostile one is refused.
- path traversal: `_SAFE_NAME`, `..`, resolved destination under the home,
  symlinked destination refused, symlinks never followed.
- duplicates, empty manifest, wrong version, oversized manifest, missing
  payload, wrong passphrase and tampered ciphertext all refuse.
- rollback: the previous file is recorded before the replace, so a failed
  commit restores it; a killed restore can leave `.nico-pre-restore` (kept
  on purpose) and `.nico-restore` (removed on the next run).
- concurrency: an exclusive lock per backup directory, one stale break
  after 6 h, a fresh lock never broken; archives are written to a unique
  temporary name and renamed.
- rotation never deletes the newest archive; no new deletion path was added.
- secrets: absent from the container (test asserts the plaintext is absent),
  logs carry counts and paths only.
- Windows DPAPI is user-scoped with UI forbidden; Linux refuses a DPAPI
  archive with a message that names the limit.

Not demonstrated (and not claimed): exactly-once restore, and survival of a
power cut at the instant of the final rename.

### 29.3 Part C — exact commands and results

| Command | Result |
|---|---|
| `pytest tests/nico/test_backup_recovery.py tests/nico/test_backup.py tests/nico/test_power_backup_schedule.py tests/nico/test_backup_timer_units.py tests/nico/test_linux_portability.py -q --tb=short` | **105 passed, 5 skipped** (24.20 s) |
| same suites, `-rs` | skips: 2 "host cannot create symlinks without privileges", 3 "POSIX file modes" |
| `pytest tests/nico/test_backup.py tests/nico/test_backup_recovery.py -q -k dpapi -v` | **4 passed** — real DPAPI round-trip and refusal tests on this Windows host |
| `pytest tests/nico -q --tb=short` | **1422 passed, 9 skipped, 1 failed** (223.26 s): pre-existing `test_doctor_nico.py::test_tool_security_checks_pass`, `Missing: desktop_elements` |
| `pytest tests/deploy -q` | **21 passed** (4.97 s) |
| `pytest tests/install tests/deployment tests/server -q` | **664 passed, 43 skipped, 4 failed** (203.16 s): 2 notarization preflight (cp1252 decoding of a subprocess pipe), 2 packaging (cp1252 read of `install.sh`, Windows path in the sdist listing) — environment failures in files this change does not touch (neither test imports `nico.backup`) |
| `ruff check` + `ruff format` on the changed Python | clean |

Linux: there is no Ubuntu runner here. The backups suites that need POSIX
modes or symlinks skip on Windows and run in the Ubuntu CI job
(`.github/workflows/linux-server.yml`, whose server job already includes
`tests/nico`).

### 29.4 Part D — Audit Fix 6 preparation (plan only, nothing implemented)

**Existing architecture.** `nico/resources.py` is a passive monitor:
`ResourceSample` (CPU, RAM, disk, optional VRAM), `ResourceThresholds` (RAM
85/95 %, CPU 90 %, disk 92 %), `ResourceState`, `should_defer()` — and a
search of `src/` finds **no caller of `should_defer`**: the monitor is
dead capability. `nico/runtime.py` owns one process-wide scheduler thread
and reports honest `active`/`error` state. `nico/scheduler.py` runs one
polling thread (`poll_interval` 60 s) whose `tick()` executes due tasks
**sequentially, with no priority and no per-task deadline**; overlapping
ticks are prevented, but a slow task delays every other task and its
reminder. `nico/models.py` refuses a model that does not fit (estimate:
Q4_K_M 0.55 GB per billion parameters × 1.15 + 1.5 GB), but nothing decides
*when* to load or unload and no load is reference-counted.
`nico/autonomy.py` handles risk tiers, quiet hours and the permission
gateway, with no resource awareness. `config.sandbox.max_concurrent`
bounds sandboxed code execution, not NICO workloads. `system/builder.py`
builds the engine, but no component holds a shared CPU/RAM/GPU budget
across the server, the scheduler and browser automation.

**Measurement on this host (idle, 2026-12-04).** Windows 10.0.26200,
8 logical CPUs, 15.7 GB RAM with 8.0 GB available, 475.8 GB disk with
173.1 GB free, torch 2.13.0+**cpu**, CUDA unavailable, NICO home 14.7 MB
in 49 files. The planned server (i5-1155G7, 4C/8T, 16 GB, Iris Xe shared
memory) has the same constraint: no dedicated VRAM, so every local model
competes with Chromium, the server and background jobs for RAM.

**Actual bottlenecks.** (1) no priority between a due reminder and a long
scheduled task; (2) no admission control for simultaneous local model
calls (server chat + scheduled task + digest); (3) the fit check is per
model, so two model users can both pass it and then thrash; (4) the
resource monitor's deferral decision is unwired; (5) `tick()` has no
deadline, so a hung task starves the queue; (6) browser automation has no
memory budget; (7) a scheduled backup has no pre-flight free-space check.

**Missing capabilities.** Task priority and queue lanes; an active-
conversation preemption signal; a model load/unload scheduler with LRU and
reference counting; per-class concurrency limits; wiring `should_defer`
into task start; per-task deadlines and a watchdog; a disk pre-check for
backups; recorded resource decisions for diagnostics.

**Proposed design (for review).**
- Priority hierarchy as six workload classes: P1 conversation/voice, P2
  real-time alerts, P3 user-requested automations, P4 monitoring/scheduled
  work, P5 nightly LeetCode, P6 weekly project development. `tick()` picks
  the highest-priority due task; an active conversation defers starting
  P4–P6 (it never kills a running task).
- Admission control: at most one local model call at a time on a CPU-only
  host, with per-class caps (P4 1, P5 1, P6 1) so P6 cannot starve P5 and
  neither can touch P1.
- A model manager: one resident model, reference-counted users, LRU
  eviction only when idle, fit check before load, an explicit "does not
  fit" error rather than a different model.
- A resource governor: wire `should_defer` into scheduler task start and
  browser automation start; defer with a visible reason instead of failing.
- Disk: require `2 × archive + 1 GB` free before a scheduled backup and
  warn at the existing 92 % threshold.
- Diagnostics: record allow/defer decisions with reasons, show them in
  `jarvis health`/`nico status`, and raise a P2 alert when critical for
  more than N consecutive samples.

**Budget proposal.** Reserve 2 GB RAM and one core for the server and UI;
model budget = min(total RAM − 4 GB, VRAM when dedicated); Chromium 1.5 GB;
P5–P6 start only when free RAM ≥ 25 % and no model call is active.

**Test strategy.** Unit tests per component with a fake clock and a fake
monitor (no `sleep`), scheduler tests with an injected store and a fake
governor, model-manager tests with a fake engine, and one integration test
that a P1 request defers a P5 task; the existing scheduler and backup
suites must stay green.

**Phases.** 1) wire deferral + active-conversation flag (no schema change);
2) add task priority and queue ordering (a `scheduler.db` migration);
3) admission control; 4) model manager; 5) browser/disk budgets;
6) diagnostics. Each phase is reviewed and tested separately, and none
changes backup behaviour.

### 29.5 Part E — follow-ups found in the codebase

- *Must fix:* task priority and active-conversation deferral (phases 1–2);
  a free-space pre-check before a scheduled backup; wiring the dead
  `should_defer` decision.
- *Should fix:* a per-task deadline/watchdog (a hung task blocks the tick
  loop); admission control for local model calls; a single-resident model
  manager; exposing resource decisions in `jarvis health`.
- *Can fix later:* a metrics history for NICO resource use; a Chromium
  memory budget; tuning per-class limits from measurements.
- *Optional:* adaptive model choice from free RAM; restricting the weekly
  project window outside quiet hours.

These come from the code (no priority field anywhere under `nico/`, no
queue lanes, no unload policy, no NICO metrics store); nothing was
measured under load, and the numbers above are one idle sample.

### 29.6 Verdict

Backup coverage is now an explicit contract: persistent components are
named, a known state file inside a runtime directory is copied rather than
dropped, and an unknown one is copied and reported (`review`) or reported
(`shadowed`). Two adversarial defects were fixed and covered by tests.
Audit Fix 6 is **prepared only**; no resource-management code was changed.

## §30 — Backup finalization: one walk, Windows test compatibility, disk pre-check

Audit Fix 5's follow-up: three improvements to the backup path, no Audit Fix 6 work.

### 30.1 One discovery snapshot (`nico/backup.py`)

`state_paths()` previously walked the home, and `_build_payload()` walked it again
for the selection plus a second time (`_review_candidates`) over every runtime
directory. `coverage()` repeated both. Two walks can see a home that changed
between them and report the same database as both copied and shadowed.

`_discover()` now performs **one** `os.walk` over the NICO home (still pruning
`_RUNTIME_TREES` and symlinks, still names-only) and returns a frozen
`_Discovery(home, files, shadowed)`. `state_paths()`, `coverage()` and
`_build_payload()` are views over that snapshot; `create_backup()` takes it once
and passes it to the build, so the manifest entries, their classification and the
two reports come from the same traversal. `_review_candidates()` is replaced by
the predicate `_review_candidate()` used inside the single walk.

Preserved: all 17 `KNOWN_STATE` components, all 28 `PROTECTED_STATE_NAMES`
(protected names still win inside an excluded directory), unknown persistent files
still copied and reported, state-looking files in runtime directories still
reported without being copied, runtime/tree pruning, no symlink following, SQLite
snapshots untouched. The snapshot holds only the selected paths and the bounded
(256) review list — no excluded-file inventory — so memory cost is unchanged.

### 30.2 Windows compatibility corrections (tests only, plus one real defect)

| Test | Cause | Correction |
| --- | --- | --- |
| `test_desktop_notarization_preflight.py` | `subprocess.run(text=True)` decoded notarytool's UTF-8 output with the locale codec (cp1252) → `UnicodeDecodeError`, `stdout` `None` | subprocess runs with `encoding="utf-8", errors="replace"` |
| `test_packaging.py::test_quickstart_installs_web_search_dependencies` | `scripts/quickstart.sh` (box-drawing characters) read with the locale codec | explicit `encoding="utf-8"` |
| `test_packaging.py::test_sdist_omits_desktop_binaries_and_rebuilds_runtime_wheel` | (a) expected wheel path built from a `Path` printed with `\` on Windows; (b) uv's output decoded with the locale codec | (a) `.as_posix()` for archive-name comparison; (b) explicit UTF-8 |
| `test_version_history.py` | `scripts/install/install.sh` / `deploy/windows/install.ps1` and git output read with the locale codec | explicit `encoding="utf-8", errors="replace"` |

**(b) was a genuine packaging defect, not a Windows artefact.** The sdist→wheel
rebuild (uv's default `uv build`, and `pip install` from an sdist) dropped
`whatsapp_baileys_bridge/dist/bridge.js`, because `.gitignore` ignores `dist/`.
The file was added to `[tool.hatch.build.targets.sdist] artifacts` (the mechanism
already used for the generated UI), so a wheel rebuilt from the sdist keeps the
compiled bridge the channel runs. The test was **not** weakened; its archive-name
comparison was only made platform-independent.

The same locale-dependent `read_text()` pattern was fixed across `tests/deploy`,
`tests/deployment`, `tests/install` and `tests/cli` (repo files and subprocess
outputs now read as UTF-8 explicitly). Remaining `read_text()` calls without an
encoding read files the same test just wrote with the default encoding.

### 30.3 Disk-space pre-check

New in `nico/backup.py`:
`estimate_backup_size()` sums the sizes of the selected files (cheap, no reads) and
inflates by `_BACKUP_SPACE_FACTOR = 1.6` (base64 container growth, ZIP, temporary
copy) plus `max(64 MiB, 10%)` headroom. `check_space()` measures free bytes on
the filesystem of the **nearest existing ancestor** of the destination (so a
directory on another mount is measured, not the home), refuses with the estimate
and the free space, and never deletes an existing backup. An unmeasurable
filesystem is refused rather than assumed to fit.

`create_backup()` checks **before** snapshotting databases into memory; the write
path still turns an `OSError` (ENOSPC, unplugged drive) into a `NicoBackupError`,
leaves no temporary under an archive name, and never touches older archives.
`restore_backup()` checks before staging (`_RESTORE_SPACE_FACTOR = 2.0` for staged
copies plus retained previous files), so a refused restore leaves the existing
state untouched. Races (space disappearing after the check) are handled by the
existing transactional write/restore and their cleanup paths.

### 30.4 Tests added (`tests/nico/test_backup_recovery.py`)

`TestSingleDiscoveryWalk` (4): one walk per backup and per coverage report;
selection/manifest/shadowed/review agree; contract still 17 components and 28
protected names; every protected name copied inside `cache|logs|runtime` then
restored.
`TestDiskSpacePreCheck` (7): fits → written; insufficient → refused with no
archive and no temp; destination on another filesystem measured (and the home's
free space not standing in); unmeasurable filesystem refused; disk vanishing
during the write → error, no archive, older backup intact, no `.nico-tmp`/
`.nico-snapshot` left; restore refused before writing with existing state intact
and no staged files.

### 30.5 Verification (Windows)

| Command | Result |
| --- | --- |
| `pytest tests/nico -q` | 1433 passed, 9 skipped, 1 failed |
| `pytest tests/nico/test_backup_recovery.py test_backup.py test_power_backup_schedule.py test_backup_timer_units.py -q` | 92 passed, 5 skipped |
| `pytest tests/deployment tests/deploy tests/install -q` | 186 passed, 43 skipped |
| `pytest tests/cli -q` | 828 passed, 4 skipped |
| `ruff check` / `ruff format` on changed files | clean |

The one failure is the pre-existing `tests/nico/test_doctor_nico.py::test_tool_security_checks_pass`
(`Missing: desktop_elements`), unrelated to backup. The 5 skips are the
POSIX-mode/symlink tests that need a POSIX host. No Linux run was performed in
this session; `.github/workflows/linux-server.yml` still covers it. Nothing was
pushed, deployed, or migrated.

## §31 — Ubuntu CI remediation for PR #16 (twelve Linux failures)

Scope: CI remediation only. No Audit Fix 6 (resource allocation, priority
scheduling, model lifecycle) work was started. Baseline: run `47279639912` on
`222fd28` → **12 failed, 3295 passed, 30 skipped**.

### 31.1 Root cause of every original failure

| # | Failure | Root cause | Fix |
| --- | --- | --- | --- |
| 1–3 | `tests/nico/test_desktop_control.py` (3) | Argument validation and the protected-process refusal sat **behind** the Windows-only gate, so a host without Win32 refused with the platform message before it validated (or validated only on Windows), and the Win32 focus test ran on Linux | `close_process` and `_find_window` validate and refuse protected names before `_windows()`; only the real Win32 focus test is `skipif(not WINDOWS)`; a Linux test asserts the platform refusal |
| 4 | `test_doctor_nico::test_tool_security_checks_pass` (`Missing: desktop_elements`) | `desktop_elements` was registered in `DEFAULT_TOOL_CAPABILITIES` with no canonical capability, while its `ToolSpec` declares `desktop:read` | Declared `desktop:read` in `security/capabilities.py` (the authoritative inventory, not the test) |
| 5 | `test_remote::test_a_file_without_an_expiry_must_be_rotated` | `PairingStore._check_permissions()` ran **after** the digest was read and could only refuse; a legacy `0644` file was therefore read and then rejected, and could never be rotated | `_load()` tightens to `0600` **before** reading and refuses when the tighten fails (read-only mount, foreign owner); Windows still short-circuits. Two POSIX tests cover correction and refusal |
| 6 | `tests/install/test_bg_state.py` | The eight `tests/install/bash/stubs/*` scripts were committed `100644`, so a Linux checkout could not execute them and the marker-protocol test failed on an empty stub log | Git index modes changed to `100755` (mode-only commits; contents unchanged) |
| 7 | `tests/core/test_rust_bridge.py` (`ModuleNotFoundError: openjarvis_rust`) | The Linux job never built the PyO3 extension, so the bridge test failed instead of exercising the real module | Job now installs the Rust toolchain, caches `~/.cargo` + `rust/target`, and runs `maturin develop` before the suites — the real extension is compiled and used, not skipped |
| 8–12 | `tests/cli/test_chat_cmd.py` (3), `tests/cli/test_skill_run_security.py` (2) | **Two confirmation layers, not a bad test input.** A NICO test (or `OPENJARVIS_IDENTITY=nico`, which makes `load_config()` apply the NICO profile) installed a process-wide `PermissionGateway` that leaked into later CLI tests. Its approval prompt consumed the `y`, then the legacy boolean `Allow execution…` prompt read EOF and reported a denial | Root autouse fixture `_isolated_process_security_state` clears `OPENJARVIS_IDENTITY` and calls `reset_default_gateway()` around every test; `ToolExecutor` treats an already-allowed, audited, single-use gateway decision as **the** confirmation instead of asking again. New test covers `y` (one call), `n` and empty input (no call), and asserts the prompt appears exactly once |

### 31.2 Files changed

Range `222fd28..d6c748f` (three commits: `8d42bdb` 30 files, `6298a7d` 1
test file, `d6c748f` the workflow fix).

- **Implementation:** `security/capabilities.py` (`desktop_elements`),
  `nico/desktop_control.py` (validation/protection before the platform gate),
  `nico/mobile.py` (tighten-then-refuse before the digest is read),
  `tools/_stubs.py` (single confirmation when the gateway already approved).
- **Tests:** `tests/conftest.py` (autouse security-state isolation),
  `tests/nico/test_desktop_control.py` (Windows-only marker, Linux refusal),
  `tests/nico/test_remote.py` (two POSIX permission tests; rotation asserts
  `0600`), `tests/cli/test_skill_run_security.py` (y/n/empty, one prompt).
- **CI:** `.github/workflows/linux-server.yml` (Rust toolchain, cargo cache,
  `maturin develop`; install the backup units before starting the timer and
  keep the argv marker outside the unit's `PrivateTmp`).
- **Formatting:** the thirteen files that failed `ruff format --check`
  (`cli/desktop_cmd.py`, `cli/serve.py`, `nico/client_sync.py`, `nico/uia.py`,
  `server/{daemon,multidevice,multidevice_routes,routes,ws_bridge}.py`,
  `tools/desktop.py`, `tests/nico/{test_multidevice,test_tls}.py`) plus one
  pre-existing `I001` in `cli/__init__.py`.
- **Modes:** `tests/install/bash/stubs/{cargo,curl,git,ollama,ollama-mock,rustup,uv,uvx}`.

### 31.3 Git executable-mode changes

Eight files, `100644 => 100755`, contents identical (verified with
`git diff --summary` and `git ls-tree`): `cargo`, `curl`, `git`, `ollama`,
`ollama-mock`, `rustup`, `uv`, `uvx` under `tests/install/bash/stubs/`.

### 31.4 Local verification (Windows, Git Bash)

| Command | Result |
| --- | --- |
| `pytest tests/nico -q` | 1434 passed, 12 skipped in 270.27s |
| `pytest` over the seven originally failing files | 252 passed, 5 skipped |
| `pytest tests/cli tests/install tests/core -q` | 1261 passed, 49 skipped in 222.94s |
| `ruff check src tests` | clean |
| `ruff format --check src tests` | 1598 files already formatted |

These are Windows results; the Linux evidence is the workflow below.

### 31.5 Ubuntu `Linux server verification` runs

| Run | Commit | Result |
| --- | --- | --- |
| [47279639912](https://github.com/Yk212006/assistant/actions/runs/47279639912) | `222fd28` | 12 failed, 3295 passed, 30 skipped (baseline) |
| [47287363680](https://github.com/Yk212006/assistant/actions/runs/47287363680) | `8d42bdb` | 3330 passed, 1 failed, 12 skipped — the failure was the **new** Linux refusal test expecting `needs Windows` while the focus path refuses at the window-listing gate; Chromium sandbox passed; the Rust extension built in 91s |
| [47288298228](https://github.com/Yk212006/assistant/actions/runs/47288298228) | `6298a7d` | **3331 passed, 12 skipped** (all twelve original failures gone); the job then failed in the backup-timer step, which no earlier run had ever reached: `systemd-analyze verify` does not install units, so `systemctl start openjarvis-backup.service` reported "Unit not found" |
| [47289211550](https://github.com/Yk212006/assistant/actions/runs/47289211550) | `d6c748f` | **success** — server suites 3331 passed / 12 skipped (101s); the backup-timer step installed the units, started `openjarvis-backup.service` and read back `backup schedule`; backup scheduler 52 passed / 2 skipped; TLS and Tailscale 150 passed; Chromium sandbox job success |

### 31.6 Other workflows (run set for `8d42bdb`, 07:12Z)

| Workflow | Result | Cause | Related to this remediation? |
| --- | --- | --- | --- |
| Bash tests (`47287363472`) | **success** | The stub `100755` fix; empty stub logs were the whole failure | Yes — resolved |
| Docker validation (`47287363414`) | success | — | No |
| Chromium sandbox job (`47287363680`) | **success** | — | No (kept passing) |
| CI (`47287363454`) | failure | `lint` fails only through its aggregate gate `test "$SECURITY_RESULT" = success`; the security jobs fail: Bandit 1 high (B324 `hashlib.sha1` at `nico/memory.py:181`), Semgrep 11 blocking findings, Rust advisories for both `rust/Cargo.toml` and `frontend/src-tauri/Cargo.toml`; `rust` job: one timing test panics (`builtin/shell.rs:1262`, `output_past_the_limit_is_truncated_without_a_timeout`), and the `POSIX shell executor` job fails on the same test; `test (Python 3.11)` 22 failed / 11 836 passed / 3 errors, mostly `security-signing`-extra TLS tests plus `test_research`/`test_audit_prune_deterministic` | No — independent; the only CI test failure this remediation owned was the new desktop message test, fixed in `6298a7d` |
| Frontend CI (`47287363421`) | failure | `npm audit` (exit 1): “4 vulnerabilities (2 moderate, 2 high)” | No |
| Desktop Build & Release (`47287363474`) | failure | `validate` cannot compile `openjarvis-desktop` (lib test): “26 previous errors”; `test-windows-arm64` was cancelled behind it | No |
| Installer integration (`47287363531`) | success | — | No |
| Deploy Documentation (`47287363457`) | success | — | No |

None of these were changed by this remediation: no Rust, frontend, dependency or
security-policy file was touched, and the `lint` job never ran `ruff` because it
exits on the security gate first (the branch's `ruff check` and `ruff format
--check` are clean — 31.4).

### 31.7 Limitations

- The twelve failures named in the task are fixed and the Linux verification
  suite passes, but the PR's overall check set stays red on the independent
  failures in 31.6 (Bandit/Semgrep/Rust advisories, one Rust timing test, a
  desktop crate that does not compile its test target, `npm audit`, and a CI
  test job that omits the `security-signing` extra).
- The backup-timer step had never run before this task; its two defects (units
  not installed, marker inside the unit's `PrivateTmp`) were found and fixed
  only because the pytest step now passes.
- No Linux result is claimed from a Windows run; every Linux number above comes
  from the linked workflow runs.
- PR #16 remains open and was not merged; nothing was deployed.

---

## 32. Audit Fix 6 — Resource Allocation, Priority Scheduling and Model Lifecycle

This section is the report for Audit Fix 6. It covers what existed before the
change (32.1), the priority architecture (32.2), connecting monitoring to
execution (32.3), the central model manager (32.4), per-workload admission
budgets (32.5), backup disk management (32.6), diagnostics (32.7), migrations
(32.8), test evidence (32.9), measurements (32.10), limitations (32.11) and the
closing report (32.12). Nothing here was deployed and PR #16 was not merged.

### 32.1 Baseline findings (phase 1)

The audit started from the real code paths, verified before editing:

| Area | What existed | What was missing |
| --- | --- | --- |
| `nico/resources.py` | `ResourceMonitor` sampling CPU/RAM/disk, `ResourceThresholds` with warn/critical, `should_defer()` returning a reason string | `should_defer()` had **no caller** outside its own tests, so nothing was ever deferred. No hysteresis, no sustained-window, no distinction between dedicated VRAM and Iris Xe's shared memory |
| `nico/scheduler.py` | Interval/cron tasks in SQLite, `tick()` running every due task in the calling thread, `recover()` for `running` rows left by a crash, Fix 5's `autonomy_blocked` gate | No priority, no deadlines, no ordering, no admission, no yielding, no worker pool: one slow task held the whole tick |
| `nico/models.py` | `pull`/`switch`/`unload`/`ensure_model_ready`, preflight disk checks, Ollama `/api/tags` and `/api/ps` introspection | No knowledge of which models were resident, no reference counting, no residency limit, no idle eviction, no deduplication of concurrent loads |
| `server/multidevice.py` (`TaskRegistry`/`TaskRunner`) | Idempotent submissions, run-once claim via `mark_running`, resume of `pending` tasks after restart | No persisted priority: a resumed queue ran in submission order |
| `tools/browser.py` | Lazy Chromium launch/reuse, `close()` | Any number of automation sessions could start mid-conversation; nothing accounted for the ~1.5 GB a Chromium session costs |
| `nico/backup.py` | Disk preflight (`check_space`, `estimate_backup_size`) from §30, never deletes old backups | The estimate was checked once, before the write; no admission and no recheck during execution |
| `server/routes.py` chat, `nico/voice_session.py` | Agent run and voice answer | No concept of an *active conversation* that background work must yield to |
| `nico/health.py` | `resources` check, informational only | Nothing executable behind it |

Bottlenecks found: unbounded tick batches; a P5 practice task could run before
an urgent notification that was due one second later; resource signals were
decorative; two models could be resident on a 16 GB host with no dedicated
GPU memory; browser automation could start while the user was talking.

Conflicting implementations: none were found, so nothing was duplicated.
`resources.py` remains the single sampler, `models.py` remains the single
provider client, and `ScheduledTask`/`SharedTask` records are the same ones Fix
5 introduced. The new `ResourceGovernor`, `AdmissionController` and
`ModelLifecycleManager` wrap those pieces; the only public API they add is
additive (`priority`, `deadline`, `reference()`), and existing calls keep their
signatures and defaults.

### 32.2 Priority hierarchy and scheduling

| Priority | Workload | `Workload` member | Source |
| --- | --- | --- | --- |
| P0 | Active conversation and voice | `CONVERSATION`, `VOICE` | server chat, `NicoVoiceSession` |
| P1 | Urgent notifications and alerts | `ALERT` | notification delivery, alerts |
| P2 | User-requested interactive automations | `INTERACTIVE`, `MODEL_LOAD`, `MODEL_INFERENCE` | device tasks, manual model pulls, inference |
| P3 | Routine monitoring and scheduled automations | `SCHEDULED`, `BACKGROUND`, `BROWSER`, `BACKUP` | scheduler, background agents |
| P4 | Weekly autonomous project | `PROJECT` | weekly project tasks |
| P5 | LeetCode practice | `LEETCODE` | practice tasks |

Priorities are persisted, not inferred per process:

- `scheduled_tasks.priority INTEGER NOT NULL DEFAULT 3` and
  `scheduled_tasks.deadline TEXT NULL`. `create_task()` accepts both;
  `_resolve_priority()` accepts an explicit int or maps a `workload` name
  through `_WORKLOAD_PRIORITY` (`leetcode` → 5, `project` → 4, ...), so an
  existing automation script that only names its workload gets the right lane.
- `shared_tasks.priority INTEGER NOT NULL DEFAULT 3` for the multi-device
  registry, so a restart resumes that queue in priority order too
  (`pending_ids()` → `ORDER BY priority ASC, created_at ASC`).
- `DEFAULT_TASK_PRIORITY = 3`: an old row, an old script or a caller that says
  nothing is routine work, never urgent and never practice.

Deadlines and overdue handling: a deadline is stored in ISO form (validated,
UTC-normalised) and an overdue task is ordered ahead of on-time work in the same
priority lane. Overdue work never interrupts a running task — it is only
ordering information, which is the difference between a scheduler and a killer.

Ordering is a single pure function, `_order_key()`:

1. effective priority (see starvation below),
2. overdue before on-time,
3. `next_run`, then `created_at` for stability.

Starvation prevention without compromise: every deferral of a background task
counts, and every `DEFERRALS_PER_PRIORITY_STEP = 3` deferrals lift its effective
priority by one step, capped at P2 (`max(P_INTERACTIVE, priority - steps)`). A
P5 practice task that has been deferred nine times therefore outranks a fresh
P4 project task — the user still wins, because the cap keeps aged background
work strictly below P0/P1. `_deferral_history()` reads the larger of the
current `deferred.count` and the preserved `resumed_from_defer.count`, so a
restart cannot reset the aging.

Cooperative yielding: `TaskYieldSignal` holds a `ContextVar`; `checkpoint()`
raises `TaskYielded` when the current thread has been asked to stand down. A
conversation start requests a yield from every task above P1
(`request_background_yield()`), and the yielded task is re-queued with
`metadata["yielded"]` and a new `next_run` — it is never terminated. Tasks that
never call `checkpoint()` are untouched; the mechanism is cooperative only,
which is why nothing is killed.

Concurrency and duplicates:

- `tick(background=True)` claims each due row atomically (`claim_task()` is a
  single `UPDATE ... WHERE status = 'queued'`) and runs it on a daemon worker
  (`MAX_SCHEDULER_WORKERS = 4`). The poll loop uses this form; the CLI keeps the
  synchronous form so `jarvis autonomy tick` still returns its results.
- A task that cannot be claimed is skipped, never run twice. A plan change
  cannot double-run a task because the claim is a status transition, and the
  Fix 5 idempotency keys are unchanged.
- Ownership, progress and results are untouched: the worker updates the same
  `ScheduledRun` row through the same `_advance()`/`finish` paths.
- Restart recovery resumes `deferred` rows once per process and `running` rows
  every cycle (the latter is idempotent because a crashed row is only marked
  failed).

### 32.3 Connecting resource monitoring to execution

`ResourceGovernor` turns passive samples into decisions:

- Samples are cached for `resource_sample_seconds` (default 30 s), so a busy
  loop cannot hammer `psutil`. Admission decisions reuse the cached sample.
- A *critical* verdict needs `resource_sustained_samples` (default 3)
  consecutive critical samples; warnings are immediate. This is what stops a
  single `ollama` compile spike from deferring a task.
- Recovery needs a level to drop by `resource_recovery_margin_percent`
  (default 5 points), which is hysteresis: a value hovering at the threshold
  cannot oscillate defer/resume.
- VRAM is reported only when a GPU actually exposes dedicated memory
  (`vram_source`); on the Iris Xe target `vram_dedicated_mb` stays `None` and
  `gpu_memory` says `shared` with the system total. No VRAM figure is invented.

| Resource | Warning default | Critical default |
| --- | ---: | ---: |
| RAM usage | 85 % | 95 % |
| CPU usage | 90 % | 98 % sustained |
| Disk usage | 92 % | 97 % |

These are starting defaults for the i5-1155G7/16 GB host, all overridable
(`resource_ram_warn_percent`, `resource_cpu_critical_percent`, ...).

`should_defer()` is now on the execution path: `_execute_task()` asks the
admission controller before it claims, and a refusal writes
`metadata["deferred"] = {reason, at, count, retry_at}` while leaving the task
`active` and advancing `next_run` by `admission_task_defer_seconds` (60 s,
capped at 900 s). The row is therefore neither lost nor busy-looped, and it
resumes automatically when it is next due and the machine is healthy.
A deferral is always explained — the decision carries the reason string
(`"RAM at 96% (critical)"`, `"an active conversation reserves the machine for
the user"`) and diagnostics list it.

Active conversations are never deferred for background pressure:
`CONVERSATION`, `VOICE` and `ALERT` are `never_deferred`, are admitted even at
critical pressure, and are marked `degraded` instead. A conversation also
blocks *new* background work through `defer_on_conversation`, which is a
property of the background workloads, not a global switch.

### 32.4 Central model lifecycle manager

`nico/model_lifecycle.py` is the single owner of local model residency; no
client or agent keeps its own manager, and `get_model_lifecycle(config)` returns
the same instance for a given configuration.

| Requirement | Implementation |
| --- | --- |
| Track loaded models | `_resident: dict[str, Residency]` with engine, size estimate, load time, last use, references |
| Track active inference references | `references` counter, incremented by `lease()` and by the cheap `reference()` |
| Prevent duplicate loads | One lock per model: a second load blocks (`wait_for_load=True`) or is deferred (`ModelLoadDeferred`), never issued twice |
| Never unload while inferencing | `unload()` and `_evict()` refuse while `references > 0` |
| Safe idle unload | `evict_idle()` releases models idle longer than `model_idle_seconds` |
| Configurable idle eviction | `model_idle_eviction_enabled`, `model_idle_seconds`, `model_keep_alive_seconds` |
| Estimate memory | `estimate()` = weights + KV/context headroom, compared with the governor's real available RAM |
| Reject or defer over-budget loads | `ModelLoadFailed` when it cannot fit, `ModelLoadDeferred` when the budget is busy or a conversation is active |
| Handle failures cleanly | A failed pull/load marks the residency failed and leaves no half-loaded entry; the next attempt retries |
| Residency limits | `model_residency_limit` (default 1), evicting the least-recently-used idle model first |
| Compatibility | `NicoModelManager.switch()`/`ensure_model_ready()` still choose the model; they now report selection to the lifecycle manager |

Two rules are architectural, not cosmetic: remote API models are excluded from
the residency count and from memory estimates (`is_local()` false → counted as
remote uses only), and a model's memory is only ever compared with measured
available RAM, never with a fabricated VRAM figure.

`reference()` is the hot-path guard: it never loads, defers or calls the
engine — it increments a reference only when the model is already resident.
Server chat (`_handle_agent`) and a scheduled run that names its model wrap
their work in it, so an idle sweep cannot evict the model currently serving a
request while adding no measurable cost to a reply.

### 32.5 Per-workload admission budgets

There is no single global concurrency limit. Each workload has its own budget
(`default_budgets()`, all overridable through `admission_max_concurrent_*`):

| Workload | P | Max | Reserved | RAM / CPU / disk limits | Yields to conversation |
| --- | ---: | ---: | ---: | --- | --- |
| conversation | 0 | 4 | 4 | none (never deferred) | — |
| voice | 0 | 2 | 2 | none (never deferred) | — |
| alert | 1 | 4 | 4 | none (never deferred) | — |
| interactive | 2 | 2 | 1 | warn / warn / critical | no |
| model_load | 2 | 1 | 0 | warn / warn / — | yes |
| model_inference | 0 | 2 | 1 | none | no |
| browser | 3 | 1 | 0 | warn / warn / critical | yes |
| background | 3 | 2 | 0 | warn / warn / warn | yes |
| scheduled | 3 | 1 | 0 | warn / warn / warn | yes |
| backup | 3 | 1 | 0 | — / critical / critical | yes |
| project | 4 | 1 | 0 | warn / warn / warn | yes |
| leetcode | 5 | 1 | 0 | warn / warn / warn | yes |

`reserved` capacity is why a notification is not blocked by a browser session:
the alert lane has its own four slots and is never deferred, while browser
sessions are capped at one. It is also why a 4 GB model load cannot start while
the user is speaking: `model_load` is capped at one, defers on a conversation
and compares the estimate with the measured free memory.

The negative cases matter as much as the positive ones: a *lower* priority
cannot take a slot held by a higher one, and a workload that is admitted while
its resource is at warning level is recorded as `degraded` rather than silently
passing.

### 32.6 Disk-space management for backups

`create_backup()` keeps §30's estimate and adds execution-time control:

1. `estimate_backup_size()` accounts for temporary copies, the SQLite snapshot
   including its WAL, archive overhead and `resource_disk_safety_margin_gb`
   (default 1 GB).
2. The operation takes a `BACKUP` admission lease with that estimate as
   `disk_gb`, so a nearly full disk refuses the backup with a reason instead of
   failing halfway.
3. `check_space()` runs again immediately before writing, because another
   workload can consume disk between preflight and write.
4. A refusal is explicit and non-destructive: the backup is never "made to fit"
   by deleting an older one. Pruning stays a user action.

The same estimate helper is reused by the diagnostics report, so the number the
user sees and the number the guard enforces cannot drift apart.

### 32.7 Server diagnostics

Three surfaces, one source (`resource_diagnostics()`):

- `jarvis resources [--json] [--tasks/--no-tasks]` prints resources,
  admission state, loaded models and task counts; `--json` returns the same
  report the tests assert on. (The command is registered on the top-level CLI
  as `resources`, so it is `jarvis resources` or `nico resources` — not
  `jarvis nico resources`. The first Linux verification pass caught the wrong
  spelling in an earlier draft of this section.)
- `jarvis health` gained a `resources` check that warns but never fails
  the report (a busy machine is not a broken installation).
- `NicoTaskScheduler.status()` embeds `resources`, `admission`, `models`,
  `task_priorities` and `deferred_tasks`.

The report contains CPU/RAM/disk pressure and levels, disk free/total, active
and queued counts, counts by priority, deferred tasks with reason and retry
time, loaded models with memory estimates and reference counts, browser
activity, the last admission decisions and resource-related failures. It never
contains API keys, credentials or message contents: the fields are counts,
levels, model names and reasons built from fixed strings.

Sampling cost is bounded by the governor cache (one sample per 30 s), and
`_open_store()` opens the scheduler database read-only and only if it exists, so
asking for diagnostics cannot create state.

### 32.8 Database migrations

Only additive `ALTER TABLE` statements — no table rebuild, no data rewrite, no
change to any existing column:

| Database | Table | Change | Default for existing rows |
| --- | --- | --- | --- |
| scheduler (`scheduler.db`) | `scheduled_tasks` | `priority INTEGER NOT NULL DEFAULT 3`, `deadline TEXT NULL` | routine (P3), no deadline |
| shared state (`nico_shared.db`) | `shared_tasks` | `priority INTEGER NOT NULL DEFAULT 3` | routine (P3) |

Both migrations are idempotent: `_migrate_tasks()` for the scheduler store and
`TaskRegistry._migrate()` for the shared registry read `PRAGMA table_info` and
add only what is absent. Existing rows keep their status, owner, idempotency
key, progress and result, so a task queued before the upgrade still runs after
it. `test_an_older_database_gains_the_priority_column_without_losing_work`
builds a pre-change database by hand and proves exactly that.

Configuration is additive too: every new key has a default in
`NicoConfig`, so an existing `config.toml` without them loads unchanged.

| Key group | Keys |
| --- | --- |
| thresholds | `resource_ram_warn_percent` 85, `resource_ram_critical_percent` 95, `resource_cpu_warn_percent` 90, `resource_cpu_critical_percent` 98, `resource_disk_warn_percent` 92, `resource_disk_critical_percent` 97 |
| smoothing | `resource_recovery_margin_percent` 5, `resource_sustained_samples` 3, `resource_sample_seconds` 30, `resource_disk_safety_margin_gb` 1 |
| admission | `admission_enabled`, `admission_task_defer_seconds` 60, `admission_max_concurrent_*` / `admission_reserved_*` for conversation 4/4, voice 2/2, alert 4/4, interactive 2/1, browser 1, background 2, scheduled 1, backup 1, project 1, leetcode 1, model_load 1, model_inference 2/1 |
| models | `model_residency_limit` 1, `model_idle_seconds` 300, `model_keep_alive_seconds` 300, `model_idle_eviction_enabled` true |

### 32.9 Test evidence

Eight new test modules, 106 tests, all on the real code paths (no stubbed
scheduler and no stub governor where the test is about governance):

| File | Tests | Covers |
| --- | ---: | --- |
| `tests/nico/test_resource_governance.py` | 18 | one sample per interval, cache expiry, `force`, sustained critical, single-spike immunity, hysteresis recovery margin, per-resource levels and reasons, worst-resource verdict, integrated vs dedicated GPU reporting, config parsing, `ResourceMonitor` back-compat, `reset`, no invented VRAM |
| `tests/nico/test_admission.py` | 23 | conversation and voice admitted under critical memory, alert not blocked by a browser, conversation never takes a background slot, deferred background work with a reason, CPU/disk pressure per workload kind, declared memory vs available RAM, disk safety margin, independent per-workload limits, reserved capacity, deferral bookkeeping, yield signal and `checkpoint()`, config-driven budgets |
| `tests/nico/test_model_lifecycle.py` | 18 | deduplicated concurrent loads, reference release, second lease without reload, residency-limit deferral, idle eviction, never evict while serving, unload refusal, eviction failure recorded, memory rejection, wait-deferral, memory pressure during inference, failed load retry, uninstalled model refused, remote model excluded from slots, config reading, diagnostics without content, estimate without loading |
| `tests/nico/test_scheduler_priority.py` | 22 | priority persisted across reopen, deadline normalisation, invalid priority/deadline rejected, clamped range, P4 before P5, P3 before both, overdue first in a lane, deferral while the user talks, resumption when free, alert through memory pressure, retry delay, double claim fails, two schedulers cannot run one occurrence twice, starvation aging capped at P2, aged work ordered first, cooperative yield and resume, crashed `running` recovery, deferred recovery on restart, idempotent recovery, `status()` fields, legacy database migration |
| `tests/nico/test_backup_disk_admission.py` | 6 | backup deferred during a conversation, admitted when free, refused on critical disk, space rechecked before the archive is written, an existing backup is never removed, estimate includes overhead and margin |
| `tests/nico/test_diagnostics.py` | 7 | report contents, no message text or credentials, active/deferred listings, no scheduler database created, a broken model manager does not break the report, readable render, CLI command registered |
| `tests/nico/test_resource_stress.py` | 8 | the eight phase-9 scenarios below |
| `tests/nico/test_task_registry_priority.py` | 4 | shared-registry priority persisted and clamped, resumed queue ordered by priority, pre-change database migrated in place, duplicate submission cannot duplicate work |

Phase-9 scenarios and their tests:

| # | Scenario | Test |
| --- | --- | --- |
| 1 | User talks to NICO while LeetCode runs | `conversation_stays_admitted_while_practice_work_is_deferred` |
| 2 | High-priority alert arrives during a weekly project task | `an_urgent_alert_never_waits_for_weekly_project_work` |
| 3 | Browser automation active with a local model loaded | `browser_automation_and_a_resident_model_coexist_under_their_own_budgets` |
| 4 | Second model requested while the first serves inference | `a_second_model_request_is_deferred_while_the_first_is_serving` |
| 5 | RAM pressure rises during background execution | `rising_memory_pressure_defers_new_work_without_killing_running_work` |
| 6 | Many scheduled tasks become due at once | `simultaneous_due_tasks_are_ordered_and_executed` |
| 7 | Server restarts with queued and deferred work | `a_restart_resumes_queued_and_deferred_work` |
| 8 | Backup starts while other workloads consume disk | `a_backup_is_refused_with_a_reason_while_disk_is_nearly_full` |

Suites run on Windows, Python 3.11.9, `uv run pytest`:

| Command | Result |
| --- | --- |
| the eight new files together | **106 passed** |
| `tests/nico` | **1540 passed, 12 skipped** (after all functional edits; the later GPU-probe cache change was then covered by the 141-test rerun below) |
| `tests/core tests/tools tests/server` | **1965 passed, 27 skipped** |
| `tests/server tests/tools/test_browser.py tests/cli` | **1410 passed, 4 skipped** |
| `tests/nico/test_model_select.py` + the eight new files + health tests, rerun after the sampler cache change | **141 passed** |
| `uv run ruff check src tests` | **All checks passed** |
| `uv run ruff format --check src tests` | **1608 files already formatted** |

The skip counts are the pre-existing platform skips (POSIX-only tests on
Windows); no test was skipped or weakened to get a pass. The pre-change
baseline for `tests/nico` was 1 434 passed / 12 skipped, and the difference is
exactly the new tests.

### 32.10 Performance measurements

Measured with a standalone script outside the repository (`nico_fix6_measure.py`
in the OS temp directory), Python 3.11.9, Windows 10 22H2, on the same class of
machine as the target (4C/8T, 16 GB). The host is a development laptop and was
not idle for all runs, so ranges are given rather than a single figure; the
numbers below are honest observations, not a benchmark claim.

| Measurement | Value | Notes |
| --- | --- | --- |
| One real resource sample (`sample_once`) | 16–47 ms | psutil reads plus the cached GPU probe; the probe used to run on every sample |
| Cached governor evaluation | 4–12 µs | what an admission decision costs when the 30 s cache is warm |
| Admission decision, conversation | 10–30 µs | healthy machine, warm cache |
| Admission decision, background work | 9–22 µs | same |
| Conversation admitted while practice holds its slot | mean 8–21 µs, p95 13–37 µs | 1 000 decisions after a conversation started and asked background work to yield |
| Model eviction guard (`reference()`) | 2–5 µs | the whole cost added to a chat turn |
| `tick()` with 50 due tasks, synchronous | 0.83 s idle, 2.2–3.0 s loaded | includes 50 claims, run-log writes and notification attempts (no notifier in the harness); ~17–57 ms per task |
| `DEFAULT_TICK_LIMIT` | 25 tasks per cycle | a batch cannot monopolise the poll loop |

The scheduling guarantees are proven by the tests above rather than by
timings: in every scenario the interactive lane was admitted (10–30 µs, no
queueing behind background work) and the background lane was deferred with a
reason instead of failing.

### 32.11 Known limitations

- **Linux not verified in this pass.** Everything here was exercised on
  Windows (Python 3.11.9). The code has no platform-specific branch beyond
  psutil, `nvidia-smi` probing and `detect_hardware()`, but the Linux run —
  systemd timer, `psutil` CPU semantics, Ollama on the target server, the real
  backup timer — is still required before this is called verified there.
- **No real GPU.** The target host has no dedicated VRAM, so the VRAM code
  paths are exercised with injected samples and `nvidia-smi`-less behaviour;
  a machine with a discrete GPU would exercise `_vram_used_mb` for the first
  time.
- **Cooperative yielding only.** A tool that never calls `checkpoint()` cannot
  be pre-empted; the design deliberately never kills a running task. A long
  browser automation therefore finishes its current step before it yields.
- **One resident model.** `model_residency_limit = 1` is the default for 16 GB
  and the inference lane reserves a slot for the user; switching models costs
  a reload. This is a deliberate trade on CPU-only hardware, configurable for
  bigger machines.
- **Shared task registry priority is ordering, not admission.** `TaskRunner`
  still starts submitted tasks immediately (each on its own thread); the
  admission budgets apply to the NICO scheduler and to browser/model work. A
  future pass could route `TaskRunner` through the same controller.
- **Notification delivery is unchanged.** `deliver_due()` still runs inside the
  tick (not on a worker), so a slow notifier can lengthen a tick; this was
  already true before the change and is not a resource-management decision.
- **Estimates, not measurements, for a failing model.** A model that cannot be
  loaded is rejected from its size estimate plus measured free memory; the
  estimate is deliberately conservative (weights + context headroom).

### 32.12 Final report

**1. What was implemented.** Persistent priority scheduling (P0–P5) with
deadlines, deferral, starvation aging and cooperative yielding; a resource
governor with caching, sustained-critical and hysteresis that now gates real
execution; per-workload admission budgets with reserved capacity for the user;
a central model lifecycle manager (residency, reference counting, load
deduplication, idle eviction, memory admission, remote exclusion); backup disk
preflight with a write-time recheck; diagnostics on three surfaces; two additive
migrations; 106 new tests; this section.

**2. Files changed.** New: `src/openjarvis/nico/admission.py`,
`src/openjarvis/nico/model_lifecycle.py`, `src/openjarvis/nico/diagnostics.py`,
`tests/nico/test_resource_governance.py`, `test_admission.py`,
`test_model_lifecycle.py`, `test_scheduler_priority.py`,
`test_backup_disk_admission.py`, `test_diagnostics.py`,
`test_resource_stress.py`, `test_task_registry_priority.py`. Modified:
`nico/resources.py`, `nico/scheduler.py`, `nico/models.py`, `nico/backup.py`,
`nico/health.py`, `nico/cli.py`, `nico/voice_session.py`,
`scheduler/scheduler.py`, `scheduler/store.py`, `core/config.py`,
`server/routes.py`, `server/multidevice.py`, `server/multidevice_routes.py`,
`tools/browser.py`, `cli/backup_cmd.py`, `cli/__init__.py`,
`tests/nico/conftest.py`, `NICO_MASTER_TECHNICAL_AUDIT.md`.

**3. Architecture before and after.** Before: a passive sampler nothing read,
a sequential tick with no priority, unbounded model/browser usage and a
backup that checked disk once. After: conversation and voice are a reserved
lane that is never deferred; background work is admitted through per-workload
budgets against a cached, hysteretic resource verdict and deferred with a
reason when it cannot run; models are residents of one manager that dedupes
loads, refuses to evict what is serving and evicts idle work; the scheduler
claims atomically, runs on a small worker pool, ages deferred work and resumes
it after restart. The single central brain is untouched: no model manager, no
memory store and no scheduler was added to any client, and the server remains
the source of truth.

**4. Database migrations.** `scheduled_tasks` gains `priority` (default 3) and
`deadline` (nullable); `shared_tasks` gains `priority` (default 3). Both are
additive `ALTER TABLE` migrations guarded by `PRAGMA table_info`, verified by a
test that builds a pre-change database (32.8).

**5. Tests executed and exact results.** 106 new tests pass; `tests/nico`
1 540 passed / 12 skipped; `tests/core tests/tools tests/server` 1 965 passed /
27 skipped; `tests/server tests/tools/test_browser.py tests/cli` 1 410 passed /
4 skipped; `ruff check` clean and `ruff format --check` clean over 1 608 files
(32.9).

**6. Resource stress-test results.** All eight scenarios in 32.9 pass: the
conversation stays admitted while practice work is deferred, an alert never
waits for a project task, a browser and a resident model coexist under separate
budgets, a second model request is deferred instead of paged in beside a model
that is serving, rising RAM defers new work without killing running work, many
due tasks are ordered by priority and each runs once, a restart resumes queued
and deferred work, and a backup is refused with a reason on a nearly full disk.

**7. Model lifecycle verification.** Load deduplication (one load for concurrent
callers), reference counting (no unload while referenced, release on lease exit),
idle eviction after the window, eviction skipped for a serving model, memory
admission against measured available RAM, clean failure and retry, uninstalled
model refused rather than substituted, remote models excluded from residency
slots, and no unload under memory pressure during inference (32.4, 32.9).

**8. Remaining risks.** A tool that never checks in cannot be pre-empted; one
resident model means model switches reload; `TaskRunner` priority orders a
resumed queue but does not itself admit; the hardware probe is cached per
process, so a GPU added at runtime needs a restart; and a very slow notification
delivery still lengthens a tick.

**9. Linux-specific verification still required.** Run the full suites on the
server, confirm the systemd timer path with the new `priority`/`deadline`
columns on a real scheduler database, confirm Ollama residency and idle
eviction on the target CPU, confirm `psutil` CPU and disk numbers match the Linux
server's real pressure, and run one real backup with the disk guard on the
16 GB host. None of that was performed here, and nothing was pushed, merged or
deployed.

---

## 32.13 Linux verification and finalization (second pass)

§32.11 and §32.12 were explicit that Audit Fix 6 had been exercised on Windows
only. This pass built the Linux evidence, and found and fixed the defects that
running the real entry points exposed.

One constraint decided the method: the development host is Windows 10, and it
has **neither WSL nor a Docker daemon** (`wsl.exe --list` reports "not
installed", `docker` is not on PATH). A genuine Ubuntu environment is therefore
only available through GitHub Actions, on `ubuntu-24.04`. No Linux result in this
section is inferred from a Windows run, and the Windows numbers stay labelled as
Windows numbers.

### 32.13.1 What this pass added

| File | Purpose |
| --- | --- |
| `scripts/linux/audit_fix6_verify.py` | Nine-section harness for the things pytest cannot show: real `psutil`/`/proc` agreement, real sampling cost, a **real nearly-full filesystem**, in-place migration of a legacy database, and diagnostics that must not leak a secret. Also provides `--seed-legacy-scheduler` and `--verify-migrated-scheduler` for the systemd check. |
| `tests/nico/test_model_lifecycle_live.py` | Five `live`-marked tests against a real Ollama: load, engine-view cross-check, deduplicated concurrent loads, idle eviction that refuses to evict a serving model, unload refusal, and installation/memory discovery without loading. |
| `.github/workflows/linux-server.yml` — `audit-fix-6` job | Runs every Audit Fix 6 module separately, then `tests/nico tests/server tests/cli`, then the harness against a mounted 96 MB tmpfs, then the two `jarvis resources` forms, and uploads the JSON report. |
| `.github/workflows/linux-server.yml` — `server-suites` steps | Seeds a pre-Audit-Fix-6 `scheduler.db`, lets a real systemd activation of the CLI migrate it as the `openjarvis` user, checks the result with raw SQL, then runs the real `jarvis backup schedule` under the unit's restrictions and proves a second wake-up creates no duplicate. |
| `.github/workflows/linux-server.yml` — `ollama-lifecycle` job | Installs Ollama, waits for it with bounded `curl --retry` readiness (no fixed delay), pulls a 0.5B checkpoint, runs the live tests, and **fails if any test skipped**. |

### 32.13.2 Defects found and fixed

1. **An integrated GPU was reported as no GPU at all.** `sample_once()` dropped
   the detected source whenever the dedicated VRAM total was zero, so the target
   host's Iris Xe would have printed `gpu_memory: none` — while §32.3 said
   `shared`. Reporting dedicated VRAM would invent capacity, but hiding the GPU
   is also wrong: Iris Xe borrows system RAM, and that is exactly what
   `shared` means. Fixed by keeping the detected `integrated` source while
   leaving `vram_total_mb` at `0.0`. Two regression tests were added:
   `test_sample_once_reports_an_integrated_gpu_as_shared_memory` and its paired
   negative `test_a_host_without_a_gpu_still_reports_none`.
2. **Three command names in §32.7 were wrong.** The section documented
   `jarvis nico resources`, `jarvis nico health` and `jarvis nico tick`. Running
   them showed `jarvis nico …` is "No such command 'nico'": the commands are
   registered on the top-level CLI as `resources`
   (`cli/__init__.py` → `add_command(nico_resources, "resources")`), `health`,
   and `autonomy tick`. §32.7 was corrected and the workflow now invokes the
   command that exists — a workflow written from the old text would have failed
   on its first step.
3. **The diagnostics report omits `tasks` when no scheduler database exists.**
   `_open_store()` returns `None` rather than creating one, so the section is
   absent on a machine that never scheduled anything. This is deliberate and was
   kept: a report must not invent a queue it never read. The workflow therefore
   asserts the four always-present sections (`resources`, `admission`, `models`,
   `storage`) and leaves `tasks` to the run that has a database.

4. **A unit test depended on the host's Ollama.** Ubuntu failed
   `test_an_idle_model_makes_room_for_the_next_one` with
   `1 model(s) are already resident (qwen2.5:3b (0 reference(s))); 'llama3:8b'
   would exceed the residency limit`. The test never injected an unloader, so
   the eviction fell through to the engine's own unload API: it passed on the
   Windows development host, which happens to have Ollama listening, and failed
   on a runner with none. It now injects `Unloader()` and asserts the eviction
   and both loader calls, so it measures the manager and cannot reach a real
   engine.
5. **A backup test depended on Windows DPAPI.** Ubuntu failed
   `test_space_is_rechecked_before_the_archive_is_written`: the assertion
expected `Not enough free space` but got the encryption refusal. The test called
   `create_backup` with no passphrase; Windows encrypts with DPAPI, Linux has no
   built-in cipher, so the command refused before the write-time recheck the
   test is about. It now passes a passphrase — the path a Linux server uses — so
   the second `check_space` call is reached on every platform.

Neither defect weakens a test: item 4 adds an assertion, item 5 makes the test
reach the code it claims to cover. Both were invisible on Windows for the same
reason — the developer host supplies what the runner does not.

6. **The live fixture lost the engine registration the suite clears.**
   `tests/conftest.py` clears every registry before each test, so the
   import-time `ollama` registration that `openjarvis.engine.ollama` performs was
   gone by the time `test_model_lifecycle_live.py`'s fixture asked for it. Ubuntu
   reported `Local engine 'ollama' is not reachable` and the five live tests
   skipped — and because the job fails on a skip, a setup failure surfaced as a
   failed job instead of a silent pass. The fixture now imports the module and
   re-registers the engine when `EngineRegistry.contains("ollama")` is false.
   Verified locally against this host's Ollama 0.40.19: the five tests skip only
   for a missing model.
7. **The service could not execute a CLI inside a home-directory checkout.** The
   migration step ran `systemd-run … User=openjarvis … $PWD/.venv/bin/jarvis`
   and exited **203 (EXIT_EXEC)**: `/home/runner` is not traversable by other
   users, so the service user could not reach the interpreter. The step now
   grants `o+x` on the four parent directories and proves the executable before
   using it — `runuser -u openjarvis -- … jarvis --version` printed
   `jarvis, version 0.0.1.dev1+unknown.g19a64e70f`. This is a deployment rule,
   not a CI quirk: a unit must not point into a directory its user cannot
   traverse.
8. **Two workflow assertions could not report their own failure, and one could
   pass without checking anything.** Steps that piped a command into `tee` hid
   that command's exit status, and the temporary-file check handed `find` `\\(`
   inside a quoted substitution: `find` rejected the expression, wrote its error
   into a pipe that only counted lines, and the "zero leftovers" assertion passed
   on an empty stream. Both were fixed (explicit `set -o pipefail`; a directory
   listing counted with `grep -c`), and the failing step now records the unit
   status, the JSON grep, the archive count and the leftover count on one line
   that the reporter annotates. With the honest check the duplicate-wake-up step
   is green: one archive, `"ran": false`, zero leftovers.

The harness itself had two bugs during development (a cache assertion built on a
zero-interval governor, and an isolation check that needed a fresh process
because the home resolves once per process). Both were fixed before the run
recorded below; they were never in a published workflow.

### 32.13.3 Migration verification

A migration test that opens `SchedulerStore` cannot prove a *service* migrated
anything — the open performs the migration. The Linux check therefore works in
this order:

1. `--seed-legacy-scheduler` writes the pre-Audit-Fix-6 `scheduled_tasks`
   schema (no `priority`, no `deadline`) with one due queued task and one run
   log, in WAL mode, as a 0600 file owned by `openjarvis`.
2. `systemd-run` starts the real `jarvis resources` as the `openjarvis` user
   with the unit's restrictions (`ProtectSystem=full`,
   `ReadWritePaths=/opt/openjarvis`, `PrivateTmp=yes`, `UMask=0077`,
   `NoNewPrivileges=yes`, `EnvironmentFile=/etc/openjarvis/env`). That command
   opens the store, which is where the additive migration runs.
3. `--verify-migrated-scheduler` reads the file with **raw `sqlite3`** and
   asserts: both columns exist, `priority` is 3 for the pre-upgrade row,
   `deadline` is `NULL`, the prompt/status/metadata are byte-identical, and the
   run log survived.
4. The harness's own `migrations` section additionally proves idempotence (a
   second open changes nothing), the same defaults for the shared multi-device
   registry, P4-before-P5 ordering after the upgrade, and a freshly created
   database with the same shape.

Backward compatibility in the other direction is covered by the shape of the
change: no column is dropped or renamed, so a database written by this build
still has every column the previous build reads.

### 32.13.4 The disk guard on a real filesystem

A mocked `shutil.disk_usage` cannot show the behaviour that matters. The
`audit-fix-6` job mounts a **96 MB tmpfs** at `/mnt/nico-tiny`, and the harness:

1. fills it until roughly 4 MB remains (below the 1 GB admission margin and
   below the 64 MB minimum free-space floor);
2. writes an "older backup" into it and records its bytes;
3. asks for a backup there and asserts the refusal names the free space, that no
   archive and no `.nico-tmp` file was created, and that the older backup is
   **byte-identical** afterwards — nothing is deleted to make room;
4. on a roomy filesystem, asserts the opposite path: the archive is written,
   `verify_backup` hash-checks every entry, the mode is `0o600`, no temporary
   file is left behind, and a second backup to the same path is refused rather
   than overwriting the first.

The systemd check adds the operational half: the archive the *service* wrote is
`0600`, `jarvis backup verify` passes on it, and a second wake-up reports
`"ran": false` and leaves exactly one archive — the schedule, the exclusive lock
and `Type=oneshot` all agree.

### 32.13.5 Ollama and the model lifecycle

The live tests are separate from the mocked ones on purpose. `test_model_lifecycle.py`
proves the bookkeeping with an injected loader; `test_model_lifecycle_live.py`
proves NICO's central manager can do the same against a real engine:

| Live check | What only a real engine can show |
| --- | --- |
| load and track | a lease produces an Ollama residency that `/api/ps` also reports |
| deduplicated load | two racing threads issue exactly one load |
| idle eviction | `keep_alive=0` actually drops the model from `/api/ps` |
| never evict a serving model | a reference blocks the sweep with `model_idle_seconds=0` |
| unload refusal | a request in flight raises instead of unloading |
| discovery and estimate | installation and memory come from the engine, and estimating does not load |

The job pulls `qwen2.5:0.5b` (a few hundred megabytes, CPU-only) rather than a
multi-gigabyte model, and greps its own output so that **a skip fails the job**:
in a job that just installed the engine and the model, a skip is a setup failure,
not a pass.

### 32.13.6 Measurements from this pass (Windows, for comparison)

Run with the same harness on the development host, so the numbers are directly
comparable with §32.10. They are Windows numbers.

| Measurement | §32.10 (first pass) | This pass |
| --- | --- | --- |
| One real sample (`sample_once`) | 16–47 ms | p50 9.9–10.1 ms, p95 14.8 ms |
| Cached governor evaluation | 4–12 µs | p50 4.2–6.0 µs, p95 4.3–10.5 µs |
| Conversation admission decision | 10–30 µs | p50 7.7–8.3 µs, p95 8.0–21.7 µs |
| Background admission decision | 9–22 µs | p50 8.7–9.2 µs, p95 9.3–10.0 µs |
| Model eviction guard (`reference()`) | 2–5 µs | p50 4.2–4.6 µs, p95 4.5–7.0 µs |
| `tick()` with 50 due tasks (limit 25) | 0.83 s idle, 2.2–3.0 s loaded | 0.75 s and 1.43 s (25 executed, 25 succeeded) |
| `tick()` with a 20 ms notifier per task | not measured | +1.6 s and +3.1 s over the same batch |

The slow-notifier figure is the honest measurement of §32.11's known limitation:
delivery still runs inside the cycle, so 25 tasks × 20 ms adds about a second and
a half to a tick. It is recorded rather than hidden.

### 32.13.7 Still not verified, and what changed in the claim

- **Cross-process admission.** The systemd backup timer runs `jarvis backup`
  in its own process, so its admission lease cannot observe the server's active
  conversation. Admission is per process by design; what protects the timer path
  is the disk recheck against the *destination* filesystem, the exclusive lock
  and `is_due`. This was always true and is now written down instead of implied.
- **Hardware.** No real Iris Xe or 16 GB laptop was available to this pass.
  `nvidia-smi`-absent behaviour, the integrated-GPU reporting and the shared
  memory semantics are covered by tests; a discrete-GPU machine would exercise
  `_vram_used_mb` for the first time.
- **The Ubuntu run itself.** Recorded in 32.13.9: four green jobs on
  `ubuntu-24.04`. What remains open there is the measurement and artifact data,
  which stays in the job log.

### 32.13.8 Local results in this pass

Run on the Windows development host after the fixes above, Python 3.11.9,
`uv run pytest … -p no:cacheprovider`:

| Command | Result |
| --- | --- |
| the eight Audit Fix 6 modules | **108 passed** (106 + the 2 VRAM regression tests) |
| `tests/nico` | **1542 passed, 17 skipped** in 450 s |
| `tests/server tests/cli tests/tools/test_browser.py` | **1410 passed, 4 skipped** in 354 s (identical to the §32.9 baseline) |
| `python scripts/linux/audit_fix6_verify.py` | **9/9 sections pass** (disk-guard tmfs section skipped locally) |
| `ruff check` / `ruff format --check` over `scripts/linux`, `src/openjarvis/nico`, the new tests | **clean** |

The suite arithmetic is exact: the pre-pass baseline was 1 540 passed / 12
skipped, this pass adds two tests (1 542) and the 17 skips are the 12 pre-existing
platform skips plus the **five live Ollama tests**, which skip on a host without
Ollama and are run by the `ollama-lifecycle` job instead. No test was weakened,
deselected or marked skipped to obtain these numbers.

The `tests/nico` run is the whole suite, not a subset: it includes the scheduler,
backup, TLS, Tailscale-refusal and multi-device modules that Audit Fix 4 and 5
added.

### 32.13.9 The Ubuntu run

The branch was pushed and the extended workflow ran on `ubuntu-24.04`. The run
quoted here is
[run 47322513304](https://github.com/Yk212006/assistant/actions/runs/47322513304),
commit `5607f8e`, 2026-12-04T11:08:52Z → 11:11:59Z, and **all four jobs are
green**:

| Job | Steps that ran green | What it proves |
| --- | --- | --- |
| `Server suites (Ubuntu 24.04)` | 21/21, including `Verify the systemd units parse`, `Seed a pre-Audit-Fix-6 scheduler database`, `Migrate that database through systemd as the service user`, `Verify the service migrated the database without losing work`, `Run the real backup unit against the migrated state`, `A second wake-up must not duplicate the backup`, the backup-scheduler suites, and the TLS / Tailscale refusal suites | a real systemd activation of the CLI migrates a legacy database as `openjarvis`, writes a `0600` archive that decrypts and hash-verifies, and does not duplicate it on a second wake-up |
| `Audit Fix 6 resource governance (Ubuntu 24.04)` | 17/17, including `Run every Audit Fix 6 module on its own`, the server and scheduler regression suites, `Verify resource management on the real filesystem` (96 MB tmpfs), the diagnostics command, the measurements and the report upload | the eight Audit Fix 6 modules pass individually on Linux, the disk guard refuses on a genuinely small filesystem, and the diagnostics report renders |
| `Model lifecycle against a real Ollama (Ubuntu 24.04)` | 15/15, including the install, the bounded readiness probe, the model pull, `Run the live lifecycle tests` and `Show what the engine kept resident` | the five live tests ran against a real engine with **no skips** (the job fails on a skip) |
| `Chromium under the unit sandbox (Ubuntu 24.04)` | 11/11, including `Launch Chromium with the server unit's restrictions` | the browser starts under the server unit's sandbox properties |

Run ids seen on the way there: `47314742524`, `47315916514`, `47316976494`,
`47318634678`, `47320438052`, `47321311096`. Every failure in them is recorded
as a defect in 32.13.2 — none was answered by skipping a test, dropping a job or
loosening an assertion.

**What the service user actually printed.** The workflow log needs a token, so
the steps re-publish their output as check-run annotations; these lines are
quoted from the annotation stream of the runs that first turned the steps green:

| Evidence | Value |
| --- | --- |
| CLI executed as the service user | `as-openjarvis: jarvis, version 0.0.1.dev1+unknown.g19a64e70f` |
| migrated scheduler, read back over raw SQL | `check: task counts: {'counts': {'active': 1}, 'by_priority': {'3': 1}, …}` |
| diagnostics sections | `['admission', 'generated_at', 'models', 'resources', 'storage', 'tasks']` |
| the archive the service wrote | `-rw------- 1 openjarvis openjarvis 5153 Dec  4 11:04 nico-backup-20261204-110443.nico` |
| second wake-up | `Finished nico-fix6-backup-again.service - … jarvis backup schedule --json`, one archive in the directory, `"ran": false` |

The migration order in 32.13.3 is the one that ran: the pre-upgrade row kept
`priority = 3`, `deadline` came back `NULL`, the run log survived, and the
`scheduled_tasks` write happened inside the unit, not in the verifying process.

**Limits of this evidence.** The harness JSON artifact, the measured Linux
timings and the `ollama` job's `/api/ps` listing all live in the token-gated job
log; the steps that produce them are green, but their numbers are not transcribed
into this document, and §32.13.6 therefore stays a Windows comparison rather
than a Linux claim. The hardware gaps in 32.13.7 are unchanged: no Iris Xe, no
16 GB laptop, no `nvidia-smi` host, so the discrete-GPU branch of
`_vram_used_mb` is still exercised only by tests.
