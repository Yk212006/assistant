# NICO Implementation Progress

Date: 2026-11-20
Branch: `feature/nico-complete-remediation`
Commit: `9664394` (nothing pushed)

Status vocabulary is the one required by the assignment: **PASS**,
**LIVE VERIFIED**, **ACCOUNT REQUIRED**, **HARDWARE REQUIRED**, **PARTIAL**,
**FAIL**, **NOT IMPLEMENTED**.

## Phase summary

| Phase | Area | Status | Evidence |
|---|---|---|---|
| 0 | Baseline & repository validation | **PASS** | `NICO_BASELINE_REPORT.md`; 651 passed / 3 skipped pre-work |
| 1 | Configuration, provider and model selection | **LIVE VERIFIED** | `nico/provider.py`, `nico/model_select.py`, `nico/resources.py`; live repair (`llamacpp` → Ollama), healthy status, real `qwen2.5:3b` inference, 7 + 12 tests |
| 2 | Task planning / agents | **PASS** / **LIVE VERIFIED** (decomposition) | `nico/planner.py`: validated plan JSON (ids, one target per step, known dependencies, no cycles, 12-step cap), Kahn dependency ordering, bounded retries, `${steps.<id>.output}` substitution, approval checkpoints that fail closed, cancellation, and dependents skipped when a dependency fails. Every step is dispatched through `ToolExecutor`, so the gateway/RBAC/taint checks still apply. `nico plan run` decomposes a goal with the local model or runs a plan file (`--dry-run`, `--json`) and refuses tools or agent steps it cannot run. Live: `12*12` then `+1` → `144.0` → `145.0`; 39 tests. Existing orchestrator, native_react and autonomy engine untouched |
| 3 | Memory & semantic search | **PARTIAL** → **PASS** (semantic recall) / **LIVE VERIFIED** | `nico/embeddings.py` adds real local vectors: Ollama `/api/embed` with `/api/embeddings` fallback, or CPU `all-MiniLM-L6-v2` (384-d) when the local Ollama build does not serve embeddings — which is the case on this machine (HTTP 501). `nico memory recall` now ranks semantically (`--lexical-only` opts out); live paraphrase 0.549 vs unrelated 0.275 where lexical ties both at 0.250. 31 new tests; `test_memory.py` unchanged and still passing |
| 4 | Voice experience | **PASS** / **LIVE VERIFIED** (global hotkey) | Unchanged faster-whisper/Kokoro stack (42 tests). New: `GlobalHotkeyWaiter` registers `ctrl+alt+n` with Windows `RegisterHotKey` so push-to-talk works from any window (`nico voice --push-to-talk --global-hotkey`); a chord already owned by another program is reported, never downgraded to the terminal. 12 new tests; live registration + real `WM_HOTKEY` round trip |
| 5 | Windows desktop control | **LIVE VERIFIED** (input) / **PASS** (files) | New `nico/desktop_control.py`, 12 new tools, CLI, 18 tests; live Notepad typing, `Ctrl+A/C/S`, saved-file match, cursor move/scroll, clipboard, 276 processes, 4 windows, 142 apps |
| 6 | Browser automation & transfers | **PASS** | Download gate + `browser_download`/`browser_upload`, 9 new tests, 27 with the guard suite |
| 7 | Google writes | **ACCOUNT REQUIRED** | Gmail send/draft/reply/forward/labels, Calendar create/update/delete/availability, Drive upload/move/trash/folder/rename, Tasks CRUD; 36 Google tests pass offline |
| 8 | WhatsApp | **PASS** (voice notes) / **ACCOUNT REQUIRED** (live link) | Voice-note download/transcription, 25 MB cap, durable dedupe file, 7 new tests |
| 9 | GitHub automation | **ACCOUNT REQUIRED** | Repository/branch/file/commit/PR/review/branch-delete operations, 7 new tests plus 38 existing |
| 10 | Amazon/Flipkart | **PARTIAL** (by provider limitation) | Wishlist, price history, target alerts, cart preparation that stops before checkout, 9 tests; no order tool exists because no provider exposes one |
| 11 | Home Assistant | **HARDWARE REQUIRED** (authorized instance) | Entity control plus automation list/create/delete with shell/restart refusal, 7 new tests plus 29 existing |
| 12 | Autonomy, scheduler, briefings | **PASS** (scheduler) / **PARTIAL** (voice delivery) | Hourly briefing builder, window/quiet-hours logic, cron registration, WhatsApp delivery path; 10 tests |
| 13 | Mobile PWA | **LIVE VERIFIED** (web leg) | Real server on this machine: 401 unauthenticated, dashboard with 11 health checks, `qwen2.5:3b` chat reply, persisted history; 3 tests plus the mobile suite; same backend as WhatsApp |
| 14 | Remote transport security | **PASS** (TLS) / **HARDWARE REQUIRED** (Tailscale client) | Self-signed certificate with SANs, TLS 1.2+, HTTPS server, real HTTPS `/healthz` round-trip in tests |
| 15 | Security & RBAC | **PASS** | Six roles, inheritance, allow/deny globs, integration grants, revocation, lockdown, audit, gateway enforcement; 14 tests |
| 16 | Backup, SSD, power | **PASS** (schedule/simulation) / **HARDWARE REQUIRED** (UPS, SSD) | Scheduled backups with verify/rotate, power monitoring with dry-run shutdown and SQLite checkpoint; 11 tests |
| 17 | Windows service & reliability | **LIVE VERIFIED** (recovery) / **HARDWARE REQUIRED** (cold boot, soak) | Server extra installed additively; `start/status/stop` live on `/health` 200; killed daemon restarted by `nico watchdog` in 20 s; restarts reuse the watched host/port; `watchdog start/stop/status` detached with self-registered PID; logon task runs the watchdog, not `serve`; journal-backed budget survives a watchdog restart; `install status` reports the live watchdog and its spent budget, not only the registration; 37 recovery tests |
| 18 | Dashboard & management UI | **PASS** | Dashboard endpoint returns live model/system/health/approvals/scheduler/backup/integration/security data; every exposed control maps to an existing CLI/API action |
| 19 | Installer & deployment | **PASS** (existing) / **HARDWARE REQUIRED** (clean machine) | `nico install status/apply/uninstall/update`, `nico doctor`, daemon `start/stop/status`, `nico backup` restore already implemented and tested; `install status` now includes the crash-recovery watchdog's live state; no clean-machine rehearsal |

## Files added in this session

| File | Purpose |
|---|---|
| `src/openjarvis/nico/planner.py` | Plan validation, dependency ordering, execution, approvals, cancellation, goal decomposition |
| `src/openjarvis/nico/desktop_control.py` | Keyboard/mouse via SendInput, clipboard, apps, processes, windows, file operations |
| `src/openjarvis/nico/provider.py` | Provider/model diagnosis and non-destructive repair planning |
| `src/openjarvis/nico/rbac.py` | Roles, inheritance, grants, revocation, lockdown, audit |
| `src/openjarvis/nico/power.py` | Battery/UPS evaluation, dry-run shutdown, power journal |
| `src/openjarvis/nico/backup_schedule.py` | Due checks, verification, rotation, destination reporting |
| `src/openjarvis/nico/dashboard.py` | Real dashboard snapshot used by the PWA |
| `src/openjarvis/nico/tls.py` | Self-signed certificate generation and TLS context |
| `src/openjarvis/nico/briefing.py` | Hourly briefing collection, rendering, delivery, scheduling |
| `src/openjarvis/nico/price_watch.py` | Wishlist, price history, target alerts, cart preparation |
| `src/openjarvis/nico/resources.py` | CPU/RAM/disk/VRAM sampling, thresholds, background monitor |
| `src/openjarvis/nico/model_select.py` | Deterministic local-model choice from complexity, memory, context, workload and preference |
| `src/openjarvis/nico/recovery.py` | Watchdog that probes the server and restarts it after a crash, with budget and journal |
| `src/openjarvis/cli/{desktop,provider,roles,power,briefing}_cmd.py` | CLI surfaces for the above |

## Files extended

- `src/openjarvis/nico/google.py`, `tools/google.py`, `connectors/{gmail,gcalendar,gdrive,google_tasks,oauth}.py` — Google writes.
- `src/openjarvis/nico/github.py`, `tools/github.py`, `connectors/github.py` — repository, branch, commit, PR, review, branch delete.
- `src/openjarvis/nico/home_assistant.py`, `tools/home_assistant.py`, `connectors/home_assistant.py` — automation CRUD.
- `src/openjarvis/nico/shopping.py`, `tools/shopping.py` — price watch and cart plan.
- `src/openjarvis/security/{permission_gateway,capabilities,data_boundary_audit,browser_guard}.py` — risk tiers, capability map, egress classification, download/upload gates.
- `src/openjarvis/nico/{whatsapp,mobile,mobile_web,remote}.py` — voice notes, dashboard route, HTTPS.
- `src/openjarvis/core/config.py` — new opt-in settings (desktop, browser, RBAC, UPS, TLS, backup, briefing, price watch).
- `src/openjarvis/cli/__init__.py` — registers the new command groups.

## Behavioural guarantees preserved

- Local-only inference is unchanged; no cloud fallback was added and no
  provider is switched automatically.
- Every new mutating tool has an explicit risk tier and, for medium and above,
  `requires_confirmation=True` in its spec.
- Deletions (files, branches, automations) are CRITICAL risk.
- All new behaviour is default-off or read-only until configured.
- No API key, phone number or token is embedded in source or tests.

## Not implemented / explicitly bounded

- Native iOS or Android apps: out of scope by design (PWA + WhatsApp only).
- Placing marketplace orders: no provider exposes a checkout API; the cart plan
  stops at review and says so in its own output.
- Cloud model providers: remain optional configuration, untested here by
  design (`local_only=true`).
- Telephony/SMS fallback: not implemented, because no compliant provider was
  selected or authorized. WhatsApp voice notes are implemented and distinct.
- Self-training or uncontrolled self-modification: deliberately not built.
