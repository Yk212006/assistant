# NICO Desktop Integration Audit

**Status:** audit only — no integration code has been written.
**Date:** 2026-11-22
**NICO repo:** `github.com/Yk212006/assistant` (checked out here, branch `feature/nico-complete-remediation`, HEAD `93379fc`)
**Nūs repo:** `github.com/potlakai/nus-desktop` (MIT, v0.2.7, © Pranav Desu)

---

## 1. Scope and method

This audit answers one question: **can Nūs Desktop become NICO's desktop, and at what cost?**

Both projects were read at source level, not from their marketing:

| Source | What was read |
|---|---|
| NICO | `pyproject.toml`, `src/openjarvis/cli/`, `server/`, `nico/`, `security/`, `tools/desktop.py`, `docs/NICO_ARCHITECTURE.md` (§1–§15), `deploy/`, `tests/nico/`, `frontend/src-tauri/tauri.conf.json` |
| Nūs | `package.json`, `electron-builder.config.js`, `src/main.js` (structure), `src/db.js` (schema), `src/smart.js`, `src/outlook.js`, `src/vault-notes.js`, `companion/index.js`, `companion/src/guide/*`, `companion/src/win/probe.*`, `supabase/schema.sql`, `docs/companion-pointing-fix.md` |

Two findings about the working tree matter before anything else:

1. **There is uncommitted work.** 16 tracked files are modified and 3 are untracked (`nico/uia.py`, `nico/uia_probe.ps1`, `tests/nico/test_uia.py`) — the read-only UI Automation probe built in the previous session. Nothing here is committed, and this audit does not commit.
2. **The audit is additive.** No integration source file has been created or modified by this task; only these four documents.

---

## 2. NICO: current architecture

### 2.1 Shape

Python 3.11–3.13, `hatchling` + `hatch-vcs`, Apache-2.0, `src/` layout, package `openjarvis`. Three console scripts: `nico`, `jarvis` (compat alias), `openjarvis-eval`.

```text
          nico / jarvis (Click, ~45 command groups)
                        │
      ┌─────────────────┼──────────────────┬─────────────────┐
      │                 │                  │                 │
   cli/*.py        server/ (FastAPI)   frontend/ (Tauri 2)  desktop/ (Tauri 2)
      │            /v1 · /api · ws        1280×800 window     second shell
      └─────────────────┴────────┬─────────┴─────────────────┘
                                 │
                            agents/  ← orchestrator · react · simple · hybrid
                                 │
                          tools.ToolExecutor
                                 │
                   security/permission_gateway
                   (capabilities · risk tiers · approvals ·
                    confirmation codes · hash-chained audit)
                                 │
   ┌──────────┬──────────┬───────┴────────┬───────────┬──────────────┐
 speech/    memory/    engine/        tools/       nico/          security/
 whisper    FactStore  Ollama · vLLM  desktop      planner        browser_guard
 Kokoro     + vectors  MLX · AFM      google       autonomy       file_policy
                       LiteLLM        github       mobile         sandbox
                                      browser      remote         audit
```

The design rule that shows up in every module docstring: **nothing is exposed until the user asks for it, and exposure is never silent.**

### 2.2 Backend APIs

`server/` is a FastAPI application with an API-key gate. Route inventory (from decorators):

| Area | Routes |
|---|---|
| Chat | `POST /v1/chat/completions` |
| Models | `GET /v1/models`, `POST /v1/models/pull`, `DELETE /v1/models/{name}`, `POST /v1/cloud/reload` |
| Approvals | `GET /v1/approvals/pending`, `POST /v1/approvals/{id}/approve`, `POST /v1/approvals/{id}/deny` |
| Channels | `GET /v1/channels`, `POST /v1/channels/send`, `GET /v1/channels/status` |
| Connectors | list, get, `connect`, `disconnect`, `oauth/start`, `oauth/callback`, `sync` (GET/POST) |
| Digest | `GET/POST /schedule`, `POST /generate`, `GET /history`, `GET /audio` |
| Research | `POST /research` |
| Ingest | `POST /ingest`, `POST /ingest/files` |
| Analytics | `GET /identity`, `POST /preference` |
| Ops | `GET /health`, `GET /v1/info`, `GET /v1/savings`, `POST /v1/telemetry/reset`, `GET /metrics`, `GET /v1/security/scan` |
| Realtime | `WS /v1/agents/events` |
| Webhooks | `/twilio`, `/bluebubbles`, `/whatsapp` (GET+POST), `/sendblue` |

The chat route is OpenAI-compatible, which is what makes NICO usable as a backend by any client — including an Electron renderer.

### 2.3 AI orchestration

- **Agents:** `agents/simple`, `react`, `orchestrator`, `hybrid/*`, `research_loop`, plus a Claude Code runner bundled as an `.mjs` sidecar.
- **Engines:** Ollama (default), vLLM, MLX (Apple), Apple Foundation Models, LiteLLM, cloud providers.
- **Model safety:** `BaseAgent._ensure_nico_model()` refuses to start when NICO is active and the configured local model is missing or does not fit memory. `nico.model_memory_guard` computes fit from installed size (×1.15 + 1.5 GB) or 0.55 GB per billion parameters. **There is no silent substitution and no cloud fallback.**
- **Memory:** `nico/memory.py` over `FactStore` with embeddings; retrieval degrades to lexical when the embedding backend is unavailable.
- **Planning:** `nico/planner.py` validates plans (ordered steps, known tools, 12-step ceiling); `nico/autonomy.py` runs them on a schedule with quiet hours and approval pauses.

### 2.4 Authentication

| Surface | Mechanism | Notes |
|---|---|---|
| HTTP API | `Authorization: Bearer <OPENJARVIS_API_KEY>` on `/v1/*`, `/api/*`, `/metrics`, `/openapi.json`, `/docs`, `/redoc` | constant-time compare; **only active when a key is configured**, so keyless loopback use is unchanged |
| WebSocket | `Sec-WebSocket-Protocol: openjarvis.auth.v1, openjarvis.key.b64url.<key>` | same key, carried in a subprotocol because browsers cannot set WS headers |
| Webhooks | per-channel signature verification | exempt from the Bearer gate by design |
| CORS preflight | real preflights (`OPTIONS` + `Origin` + `Access-Control-Request-Method`) bypass the gate | prevents breaking CORS |

**There are no user accounts.** NICO is single-owner: one machine, one assistant, one policy. This is the single most consequential fact for the integration, because Nūs is built around Supabase accounts and a paid plan.

### 2.5 Mobile device authentication

This is the closest thing NICO has to multi-device identity, and it is a good foundation:

```text
  nico mobile pair  ──►  12 chars from a 32-char alphabet (no I/O/0/1)
                         stored as SHA-256 only · TTL 1 h · 8 failures → 5 min lockout
        │
        ▼
  phone pairs  ──►  per-device token  nico_<…>  (SHA-256 digest stored)
                    TTL 30 days · revocable one device at a time
        │
        ▼
  nico remote devices issue|list|revoke
```

Supporting rules, all enforced in `nico/mobile.py` / `remote.py`:

- an **empty WhatsApp allow-list denies everything**; unknown senders are ignored, not answered;
- a message never counts as approval unless it is an explicit `/approve <id>` from an allow-listed contact;
- **critical approvals still need the confirmation code shown where the action was requested** — the phone never receives it;
- bind policy: loopback is local, `100.64.0.0/10` is Tailscale-private, LAN needs explicit opt-in, wildcard binds are loud;
- pairing fails closed if the pairing file is missing.

### 2.6 Data stores

| Store | Purpose | Notes |
|---|---|---|
| Approvals DB (SQLite) | pending/granted/denied decisions | single-use approvals, TTL 900 s |
| Mobile DB (SQLite) | paired-device chats, conversation continuity | shared by web and WhatsApp |
| Device registry (SQLite) | per-device token digests, labels, TTL | revocation is per device |
| Audit log | hash-chained JSONL + rotation/archives | read-only archive inspection behind `audit:read` |
| Memory | `FactStore` + embeddings | local |
| Server session store | chat sessions for `/v1/chat/completions` | in-process/SQLite depending on config |

All of it lives under the user's config dir. **Nothing is synchronized between machines today.** Remote access is "reach this one machine", not "share state across machines".

### 2.7 Permissions

`security/permission_gateway.py` is the authority, not the tools:

- **Capabilities:** `desktop:read`, `desktop:control`, `desktop:input`, `screen:capture`, `filesystem:read/write`, `network:fetch`, `code:execute`, `system:admin`, `audit:read`, `tool:invoke`, `channel:send`, `schedule:create`, …
- **Risk tiers:** `read_only < low < medium < high < critical`; per-tool overrides take precedence over capability floors; unknown tools default to **medium**.
- **Approvals:** single-use, with an id and a confirmation code, TTL 900 s, `auto_approve_max_risk = "low"` by default.
- **Audit:** hash-chained, rotatable, with held-back rows surfaced in `health` and `doctor`.
- **Injection defence:** every tool with `is_local = False` has its output scanned and HIGH/CRITICAL findings fenced before the model sees them.

For the integration this means: **any new desktop surface must call tools, never touch the OS directly.**

### 2.8 Voice

- Wake word `nico` (spoken requests must start with it), or push-to-talk `ctrl+alt+n`.
- Local STT: faster-whisper. Local TTS: Kokoro. Under `local_only = true`, cloud voices are refused.
- `nico/voice.py` + `voice_session.py` implement the loop; `nico voice --devices` lists real hardware.

### 2.9 Tests

**55 test modules in `tests/nico/`**, covering gateway, bypass attempts, RBAC, security profiles, voice, mobile, remote, autonomy, planner, WhatsApp, Google, GitHub, browser guard, home assistant, installer, TLS, backup, recovery, health retention, log rotation — and, as of the previous session, `test_uia.py`. The wider `tests/` tree covers CLI, server, security and evals.

This is a materially better verification story than Nūs's, and it is the main reason the integration must not route around the gateway.

### 2.10 Desktop today

- `frontend/`: Vite-built UI in a **Tauri 2** shell; one 1280×800 opaque window; updater plugin pointed at GitHub releases; `openjarvis://` deep links.
- `desktop/`: a second Tauri app in the tree.
- A native macOS overlay exists (`frontend/src-tauri/src/lib.rs` ~2934, `NSPanel` + `WKWebView`) — **macOS only, and it is a chat overlay, not a screen-wide annotation layer**.
- Python arrives as a sidecar through the `openjarvis-rust` PyO3 crate, not as a bundled interpreter.
- Windows install is a **per-user bootstrap script** (`deploy/windows/nico-install.ps1`): no admin, uv-based, optional logon task, shim under `%LOCALAPPDATA%\NICO`. Not an installer.

---

## 3. Nūs Desktop: current architecture

### 3.1 Shape

Electron 43, plain JavaScript (no framework, no bundler), `sql.js` (SQLite compiled to WASM) as the only database. Two windows in **one main process**:

```text
  src/main.js (66 KB) ── Electron lifecycle, windows, IPC, OAuth loopback
        │
        ├── renderer/  dashboard: app.js 180 KB, Today / Review / Map / Calendar / Email
        │
        └── companion/index.js (72 KB)
                 overlay BrowserWindow: transparent, frameless, skipTaskbar,
                 alwaysOnTop, sized to one display's workArea, click-through,
                 setContentProtection
                 ├── renderer/knot3d.js · strand.js · renderer.js · pcm-processor.js
                 └── src/  guide/ · win/probe.ps1 · screen.js · llm.js · stt.js
                           proactive.js · store.js · context-pack.js · walkthroughs
```

Dependencies: `@anthropic-ai/sdk`, `@google/genai`, `openai`, `@supabase/supabase-js`, `electron-updater`, `mammoth`, `pdf-parse`, `sql.js`.

### 3.2 Local database

`src/db.js` — 14 tables, all local, 512 MB cap (configurable to 2 GB):

| Group | Tables |
|---|---|
| Academic | `courses`, `grade_weights`, `assignments` |
| Work | `tasks`, `task_steps`, `reminders` |
| Content | `sources` (raw text moved to files, `content_path`/`content_bytes`) |
| System | `integrations`, `automations`, `preferences`, `app_meta`, `activity` |
| Companion | `companion_sessions`, `companion_messages` |

Persistence is unusually careful and worth keeping: atomic replace with a `.bak`, a `save_generation` counter verified across the export, `PRAGMA quick_check` on every candidate, a three-way recovery path, and typed error messages for full disk / locked file / read-only volume. Transcript writes are batched at 100 ms because `persist()` rewrites the whole file.

### 3.3 AI providers

`companion/src/llm.js` speaks OpenAI, Anthropic, Gemini and NVIDIA; `src/ai.js` drives the desktop's Claude calls. Keys are **bring-your-own**, stored via `src/secrets.js` in the OS keychain. The guide is pinned to a specific model because a cheaper one answered 4× slower with prose instead of JSON.

### 3.4 Catalog of features as implemented

| Feature | Reality |
|---|---|
| **Syllabus processing** | PDF/DOCX/text → model extraction → **confirm before save** → `courses`, `grade_weights`, `assignments` with `source_confidence` |
| **Calendar** | `.ics` parser (`parseIcs`) and a `calendar_file` integration; Google Calendar is listed as `needs_credentials` — **no live sync is implemented** |
| **Smart tasks** | `decomposeTask()` is a **keyword template** (exam / essay / problem / default), always 5 fixed steps, rounded to 5 minutes. `nextScheduledAt()` is daily/weekly only. **No model involved.** |
| **Knowledge graph** | **Does not exist.** `vault-notes.js` writes a create-only markdown note with YAML frontmatter and a `[[Jarvis]]` wikilink into an external Obsidian-style vault under `notes/companion/`. No index, no backlinks, no embeddings. This must be stated plainly in any plan that lists it as a Nūs feature. |
| **Email** | Outlook via Microsoft Graph: OAuth PKCE on a random loopback port, tokens in the keychain, inbox/sent reads, optional `Mail.Send`, draft-and-copy fallback, explicit admin-consent message for school tenants |
| **Voice** | Local `whisper.cpp` (binaries in `extraResources`, model downloaded to userData), dual-channel capture (mic + system loopback), per-channel transcripts, audio retention opt-in |
| **Companion / Knot** | Screen-wide transparent overlay, 5 hotkeys, push-to-talk with key-up via the probe, guide state machine `idle→reading→unwinding→pointing`, learn-once walkthroughs, password/card refusal, proactive nudges |
| **Guide** | One model call per step; UI Automation supplies rectangles; strict JSON contract; reconcile; click-verification by bitmap hash; replay with zero model calls |
| **Accounts and billing** | Supabase auth (OAuth + email), `profiles` / `subscriptions` / `devices` / `events` / `install_events`, Stripe checkout + webhook + portal, `entitlement()` fails closed |
| **Telemetry** | Anonymous `install_events` through a `track` edge function; content columns are forbidden by policy, not convention |
| **Packaging** | electron-builder: Windows NSIS one-click per-user + **portable x64**; macOS DMG arm64+x64 with ad-hoc signing or Developer ID + notarization; **no Linux target**; `electron-updater` (disabled on macOS until notarized); `nus-desktop://` protocol |

### 3.5 Server-side data model

`supabase/schema.sql` is explicit that **no user content ever leaves the device**: syllabi, courses, tasks, sources, chat, transcripts and audio stay in `nus.db`. The server holds identity, entitlement, device rows and counters, with RLS on every table and no INSERT policy on `profiles`/`subscriptions` (triggers and the Stripe webhook with the service role are the only writers). `devices` exists as an anchor for future per-device sync state — **it is a placeholder, not a sync implementation**.

---

## 4. What Nūs does *not* have (myth control)

Four claims need retiring before planning, because each one changes the work estimate:

1. **No knowledge graph.** Markdown notes into an external vault, nothing more.
2. **No smart scheduling.** Five canned steps per task; no dependency graph, no capacity model, no model call.
3. **No cross-device sync.** `devices` is a table with no client; nothing syncs.
4. **No Linux build and no signed installer.** Unsigned Windows, ad-hoc macOS unless Apple credentials exist.

Conversely, three Nūs capabilities are *better* than their reputation and worth taking seriously: the overlay window (Windows-proven), the guide loop (a genuinely novel interaction with a defensible contract), and the packaging pipeline (NSIS + portable + DMG in one config with env-driven signing).

---

## 5. The integration seam

The two projects meet at exactly one place: **NICO's HTTP/WS API**. Nūs has no backend to preserve; NICO has no desktop UI worth keeping. That is a favourable shape.

```text
   Nūs-derived Electron main process          NICO Python backend
   ─────────────────────────────────          ───────────────────
   windows · tray · overlay · shortcuts       agents · tools · gateway
   whisper.cpp · local DB · UX          ───►  /v1/chat/completions
   NO AI keys, NO tool execution  ◄───        /v1/approvals · /v1/models
                                              /api/* · WS /v1/agents/events
```

The hard part is not the transport. It is that Nūs's renderer today believes the main process *is* the intelligence, and that every Nūs decision about keys, tools and data must be re-pointed at NICO's policy without weakening either system.

---

## 6. Audit conclusions

1. **Feasible, with one architectural decision to make:** Electron (Nūs's shell) or Tauri (NICO's shell) as the product. Recommendation and trade-offs are in `NICO_DESKTOP_ARCHITECTURE.md`.
2. **NICO's backend and policy layer are the asset, not the obstacle.** Every desktop action already exists as a gated tool; nothing about the integration needs new OS-level capability.
3. **Nūs's data model is domain-specific and should be preserved as a local store**, not mapped onto NICO's memory or rewritten into the server schema.
4. **Multi-device is the largest genuinely new subsystem.** NICO has per-device tokens and no sync; Nūs has a `devices` table and no sync. Neither can be extended into "optional encrypted sync" without a new design.
5. **Four Nūs claims are unsupported by its code** (§4). Any plan that budgets for "port the knowledge graph" or "port smart scheduling" is budgeting for new features, not reuse.

---

## 7. Evidence index

| Claim | Source |
|---|---|
| API-key gate, WS subprotocol | `src/openjarvis/server/auth_middleware.py` |
| 16 desktop tools, risk tiers | `src/openjarvis/tools/desktop.py`, `security/permission_gateway.py` |
| Pairing/token rules | `src/openjarvis/nico/mobile.py`, `nico/remote.py` |
| NICO layering | `docs/NICO_ARCHITECTURE.md` §1–§15 |
| Nūs schema | `src/db.js` `SCHEMA` |
| Nūs targets/signing | `electron-builder.config.js` |
| No content server-side | `supabase/schema.sql` header |
| Smart-task templates | `src/smart.js` `decomposeTask` |
| Vault notes, no graph | `src/vault-notes.js` |
| Outlook PKCE | `src/outlook.js` |
| Guide loop constants | `companion/src/guide/{session,pointing,verify}.js` |
| 287 Nūs tests at that point | `docs/companion-pointing-fix.md` (historical, not current) |
