# NICO Desktop Architecture

**Status:** proposed — awaiting review. No implementation code exists for this design.
**Date:** 2026-11-22
**Inputs:** `NICO_DESKTOP_INTEGRATION_AUDIT.md`, `NICO_DESKTOP_FEATURE_MATRIX.md`

---

## 1. Principles

Five constraints drive every decision below.

1. **NICO is the only authority for actions.** The desktop UI never executes a tool, never holds a provider key, and never talks to the OS on its own. It asks NICO; the gateway decides.
2. **Local-first, not local-only.** The app must be fully useful with no network, no account and no server. Sync is optional and never authoritative.
3. **Nothing is exposed until asked for.** Same rule as NICO's server: loopback by default, explicit opt-in for LAN, no silent telemetry, no silent capture.
4. **One shell, one updater, one protocol.** Two shells and two updaters is a security and support hazard. See §3.
5. **Preserve what already works.** NICO's gateway, tests and packaging checks survive intact; Nūs's overlay, durability work and domain model survive intact.

---

## 2. Target shape

```text
┌──────────────────────────────────────────────────────────────────────────┐
│  NICO Desktop  (Electron shell, derived from Nūs)                        │
│                                                                          │
│  ┌────────────────────┐   IPC (allowlisted)   ┌──────────────────────┐  │
│  │ Renderer           │◄─────────────────────►│ Preload              │  │
│  │ sandbox · no node  │                       │ contextBridge only   │  │
│  └────────────────────┘                       └──────────┬───────────┘  │
│                                                          │              │
│                                     ┌────────────────────▼───────────┐  │
│                                     │ Main process                   │  │
│                                     │  · windows, tray, shortcuts    │  │
│                                     │  · overlay + strand            │  │
│                                     │  · domain DB (sql.js)          │  │
│                                     │  · whisper.cpp                 │  │
│                                     │  · session token (memory only) │  │
│                                     └───────┬───────────────┬────────┘  │
└─────────────────────────────────────────────┼───────────────┼───────────┘
                                              │ HTTP/WS       │ spawn
                                   loopback, Bearer token     │
                                              ▼               ▼
                              ┌───────────────────────┐  ┌─────────────────┐
                              │ NICO backend          │  │ nico serve      │
                              │ /v1 /api /ws          │◄─┤ (python, child) │
                              │ agents · tools        │  └─────────────────┘
                              │ permission gateway    │
                              │ audit · memory        │
                              └───────────┬───────────┘
                                          │
                                   Ollama / local engines
```

The Electron main process is a **client and a host**, not an intelligence. Its jobs: own the OS surface, own the local domain data, and carry the session token that the renderer must never see.

---

## 3. Shell decision (the one call that shapes everything)

### Options

| Option | What it means | Cost | Risk |
|---|---|---|---|
| **A. Electron becomes NICO Desktop** (recommended) | Port Nūs into a new app dir; keep the Tauri app as a secondary console client of the same HTTP API | Medium | Two clients to keep working |
| B. Tauri becomes the product | Rebuild Nūs's overlay, shortcuts, tray and renderer in Tauri + React | High | Rewriting 60 KB + 180 KB of working UI; Windows overlay unproven in Tauri |
| C. Ship both as equals | Two product shells, two updaters, two IPC surfaces | Low now, high forever | Divergence, doubled security review |

### Recommendation: A

- Nūs's overlay is **only proven in Electron on Windows** — the hard part of the product already works there.
- Nūs's packaging pipeline (NSIS + portable + DMG, env-driven signing) is more complete than anything in this repo.
- NICO's Tauri app is a **dashboard**, not a screen overlay; keeping it as a console client preserves it without pretending it is the product.
- The Python backend is HTTP, so shell choice is genuinely free.

### Consequences, stated plainly

- **Tauri stops receiving new features.** It keeps working against the same API, receives security fixes only, and must be documented as the console/diagnostics UI.
- **The Tauri updater is disabled at cutover.** One feed, one updater. Two auto-updaters on one machine is how users get downgraded and how support gets impossible.
- **Nūs's renderer is ported, not rewritten.** Vanilla JS stays vanilla JS in v1. A React rewrite is a separate decision with its own budget.
- **A new directory is created** (`desktop/electron/`) rather than renaming `desktop/`, so the existing Tauri build keeps working from day one.

### Decision record

An ADR (`docs/adr/0001-desktop-shell.md`) should be committed with this decision and its revisit trigger: *if the Electron overlay cannot be made to behave on Linux, revisit per-platform shells rather than switching wholesale.*

---

## 4. Trust boundaries

| Layer | Trust | Holds | Rules |
|---|---|---|---|
| Renderer | Untrusted | nothing secret | sandbox, `contextIsolation`, no node, strict CSP, no remote content |
| Preload | Trusted, tiny | an allowlist | one function per IPC channel; no dynamic channel names |
| Main | Trusted | DB, audio, session token | never renders untrusted HTML; validates every IPC payload |
| NICO sidecar | Trusted | tools, keys, policy | listens on loopback only; Bearer token required |
| OS | — | — | every action is a gateway-approved tool call |

### The session token

At launch, main generates 32 random bytes, passes them to the child as `OPENJARVIS_API_KEY`, and keeps them in memory.

- **Never written to disk.** A crash loses it; the next launch makes a new one.
- **Never sent to the renderer.** The renderer calls IPC; main attaches the header. This is the difference between "an XSS can read the screen" and "an XSS can run `desktop_mouse`".
- **Never logged.** Redact `Authorization` in main's logger, and verify that in a test.

### Why not let the renderer call HTTP directly?

Because the renderer displays untrusted text (syllabus bodies, screen captures, email previews, model output). A renderer with a bearer token is a renderer that can call `desktop_keys` and `desktop_file_manage`. The IPC proxy costs one hop and removes an entire class of escalation.

---

## 5. Backend contract

The desktop uses only what already exists.

| Need | Endpoint | Notes |
|---|---|---|
| Chat turn | `POST /v1/chat/completions` | OpenAI-compatible; `stream: true` for tokens |
| Tool approvals | `GET /v1/approvals/pending`, `POST /v1/approvals/{id}/approve|deny` | the overlay's "Yes / Not now" is this |
| Models | `GET /v1/models`, `POST /v1/models/pull` | first-run model setup |
| Health | `GET /health`, `GET /v1/info` | readiness gate before enabling chat |
| Live events | `WS /v1/agents/events` | approvals and run progress |
| Ingest | `POST /ingest`, `POST /ingest/files` | syllabus/PDF ingestion path (optional in v1) |

### Readiness, not optimism

```text
  main starts  ──► spawn `nico serve --port 0`  ──► read the bound port from stdout
       │                                              │
       │                                    poll GET /health (bounded, 15 s)
       │                                              │
       ├─ ready ──► enable the UI, attach WS          │
       └─ failed ─► show the reason + "Open logs"     │
                    never a blank window
```

A desktop that silently shows an empty dashboard because the sidecar died is the failure mode to design out. The child's stderr is captured to a rotating log under userData and surfaced in a diagnostics pane.

### Desktop context (the one new payload)

The academic store stays in main. To let NICO answer "what's due this week", main sends a **bounded context block** (≤ 4 KB) with the turn: courses, next 10 tasks, overdue count. It is user-supplied context, not memory: NICO fences and labels it as such, and never persists it without consent.

Rejected alternative: a Python tool that reads the Electron DB. It would require a second IPC bridge, a second schema owner, and it lets the model query arbitrary local data through the gateway instead of receiving a bounded summary.

---

## 6. Data ownership

| Data | Owner | Location | Leaves the machine? |
|---|---|---|---|
| Courses, grades, tasks, sources, activity | Electron main (`sql.js`) | userData `nico.db` | never |
| Companion sessions + transcripts | Electron main | same DB | never |
| Audio | Electron main (opt-in) | userData `audio/` | never |
| Walkthroughs | Main, JSON | userData `walkthroughs.json` | via sync only, sealed |
| Provider keys | NICO (keyring/config) | NICO config dir | no |
| Approvals, audit, memory | NICO | NICO config dir | no |
| Device tokens | NICO `DeviceRegistry` | NICO config dir | digest only, local |
| Sync ciphertext (optional) | peer or relay | transport | yes, sealed |

Two databases, one owner each, no shared schema. That is deliberate: merging them would force NICO to understand semesters and force the desktop to understand audit chains.

### Migration of Nūs data

An importer reads an existing `nus.db` (read-only, copy first) and writes the NICO store:

```text
  nus.db ──► verify (PRAGMA quick_check) ──► copy to nico.db.new ──► strip Nūs-only tables
        ──► rewrite paths under userData ──► generation counter ──► atomic swap
```

Nothing is deleted from the source file; the importer never writes to `nus.db`.

---

## 7. Identity and multi-device

### 7.1 The account question

NICO has **no accounts**. Nūs has Supabase accounts and Stripe. The brief forbids breaking NICO and forbids silently copying Nūs. So:

| Option | Verdict |
|---|---|
| Adopt Supabase + Stripe into NICO Desktop | **Rejected for v1.** It makes NICO depend on a vendor account system, contradicts local-first, and the Stripe code is a business NICO does not have. |
| No identity; single-device only | **Rejected.** Fails the multi-device requirement. |
| **Owner identity from a keypair + the existing device registry** | **Chosen.** Local-first, no vendor, uses what NICO already enforces. |

### 7.2 Device identity

```text
  Device A (first run)
    generate X25519 identity keypair + Ed25519 signing keypair
    show a 12-char pairing code (NICO's existing alphabet, SHA-256 stored, TTL 1 h)
        │
  Device B  ── enter code ──►  A verifies digest + TTL + lockout
        │
        ├─ B sends its public keys + a random nonce
        ├─ A shows a 6-digit fingerprint; the human compares both screens
        ├─ A seals the account data key to B's X25519 key
        └─ A records B in the DeviceRegistry (label, digest, TTL 30 days)
```

This is NICO's existing pairing model with a key exchange added. The fingerprint comparison is the one place a human must act; it defeats a code-interception attack that a bare pairing code allows.

### 7.3 Revocation

```text
  nico remote devices revoke <id>
        ├─ delete the token digest
        ├─ bump the key epoch
        ├─ re-wrap the data key for every remaining device
        └─ publish a revocation record the peers apply on next contact
```

**Honest limitation:** a revoked device keeps whatever plaintext it already decrypted. Revocation stops future data, not past data. Say so in the UI rather than implying remote wipe.

---

## 8. Sync design (optional, encrypted, peer-first)

### 8.1 Transport

```text
  v1: peer-to-peer over the owner's tailnet (NICO already detects Tailscale)
      device A ── HTTPS + device token ──► device B
      no relay, no server, no account

  v2 (optional): a relay that stores ciphertext only, for devices that are
      never online together. Out of scope until v1 is proven.
```

LAN sync requires the same explicit opt-in NICO already enforces for LAN binds. Loopback-only remains the default.

### 8.2 Record shape

Every syncable row becomes an operation, not a state:

```json
{
  "op_id": "uuid",
  "device_id": "…",
  "hlc": "2026-11-22T10:31:02.118Z-0007-a1b2",
  "table": "tasks",
  "row_id": 42,
  "fields": {"title": "…", "due_date": "2026-11-30", "done": 0},
  "deleted": false
}
```

- **HLC** (hybrid logical clock) gives a total order without trusting wall clocks.
- **Field-level last-writer-wins** for scalars, so two devices editing different fields of one task both win.
- **Set union** for `task_steps` and tags.
- **Tombstones** for deletes, retained 90 days.
- **Graded values** (`score_pct`, `weight_pct`) are flagged: a concurrent edit raises a visible conflict instead of silently picking a winner. Grades are the one place where a wrong merge is worse than a prompt.

### 8.3 Encryption

```text
  account data key  (32 bytes, random, created once)
        ├─ wrapped for device A  (X25519 sealed box)
        ├─ wrapped for device B  (X25519 sealed box)
        └─ recovery: 24-word phrase shown once at setup

  each sync payload:  AES-256-GCM(data key, nonce, plaintext = ops batch)
  transport:          TLS (tailnet) or Noise-style handshake over LAN
  relay (v2):         stores ciphertext + op ids only; no schema, no keys
```

The SQLite file itself is **not** encrypted in v1. Full-database encryption (SQLCipher) is a separate decision with a migration cost; the sync payload is encrypted even when the local file is not. State that in the UI copy rather than overclaiming.

### 8.4 Offline

```text
  edit ──► local commit ──► outbox (append-only) ──► peer reachable?
                                                       ├─ yes: push, pull, merge
                                                       └─ no:  stay queued
  on start ──► reconcile from last HLC cursor per peer
  conflict ──► resolve by rule ──► or surface in a "Needs review" list
```

Nūs's `nus-outbox.js` is the seed for this; it currently ships analytics events and must be generalised, not reused as-is.

---

## 9. Packaging and distribution

| Target | Format | Signing | Notes |
|---|---|---|---|
| Windows | NSIS one-click, per-user + **portable x64** | Azure Trusted Signing or PFX (`WIN_CSC_*`), env-driven | Keep Nūs's config; add the Python bootstrap step |
| macOS | DMG, arm64 + x64 | Developer ID + hardened runtime + notarization | Ad-hoc fallback keeps the app launchable unsigned, with a Gatekeeper prompt |
| Linux | AppImage + `.deb` | none in v1 | **New work.** Global shortcuts need X11; Wayland is documented as unsupported for the overlay |

### The Python problem

NICO's engine is Python. Three options:

| Approach | Verdict |
|---|---|
| Require a prior `nico install` | **v1 default.** The app detects a missing engine and runs the existing per-user bootstrap (`deploy/windows/nico-install.ps1` equivalent), showing real progress. |
| Bundle `uv` + create a venv on first run | v1.1, for users who have never opened a terminal |
| PyInstaller one-file sidecar | v2; ~200–400 MB, and antivirus false positives are a known cost |

The first-run experience must be honest: "NICO needs a local engine (~X GB). Install now / point at an existing install." No silent multi-gigabyte downloads.

### Update

One feed (GitHub releases), one updater (`electron-updater`). The Tauri app's updater is switched off in the same release. Delta updates and staged rollout are out of scope for v1.

---

## 10. Security hardening checklist (must pass before release)

- [ ] Renderer: `sandbox: true`, `contextIsolation: true`, `nodeIntegration: false`, CSP with no `unsafe-eval`.
- [ ] Preload exposes a fixed channel list; a test asserts no dynamic channel is reachable.
- [ ] Session token: memory only, redacted from logs, never serialized into IPC payloads.
- [ ] Backend binds loopback; `Host`/`Origin` validation on the API so a browser cannot be used for DNS-rebinding against `127.0.0.1`.
- [ ] Every mutating IPC handler validates its payload shape and size (files, paths, coordinates).
- [ ] Capture stays opt-in (`screen_awareness`) and each capture is a gateway decision, not a background right.
- [ ] Sensitive-field refusal applies to UI Automation *and* screenshots before any upload.
- [ ] Overlay excluded from capture (`setContentProtection`) by default, with the documented escape hatch.
- [ ] No provider keys in the renderer, no keys in `localStorage`, no keys in crash reports.
- [ ] Audit redaction test: tokens, paths, email bodies never appear in the audit log.
- [ ] Telemetry: one destination, one switch, and the switch honoured by both processes.
- [ ] Dependency review: Electron and its Chromium version pinned, with a documented update cadence.

---

## 11. Risks

| Risk | Likelihood | Impact | Mitigation |
|---|---|---|---|
| **Licence/brand**: MIT code into an Apache-2.0 tree, plus the Nūs name and marks | High | High | Keep the MIT notice per ported file; rename every user-facing string; do not ship Nūs icons/art; ADR records the provenance |
| Renderer gains a powerful local API | Medium | Critical | IPC proxy, no token in renderer, loopback + Origin checks, gateway on every call |
| Two shells diverge | High | Medium | Tauri frozen to security fixes; a shared client contract test |
| Python sidecar install fails on a fresh machine | High | High | Detect, explain, link to the bootstrap; never a blank window |
| macOS notarization fails on nested binaries (whisper, python) | Medium | High | Sign nested code first; test on a clean machine; keep the ad-hoc path documented |
| Sync merges two grade edits wrongly | Medium | High | Conflict prompts for graded values; never silent LWW there |
| Encryption overclaim ("your data is encrypted") | Medium | High | Precise copy: payload encrypted in transit and at rest *for sync*; local DB not encrypted in v1 |
| Linux overlay shortcuts broken under Wayland | Certain | Medium | Ship X11 support, detect Wayland, say so |
| Unsigned build SmartScreen/Gatekeeper friction | High | Medium | Signing certificate as a release prerequisite, not a task |
| Test debt: Nūs has JS tests only, NICO has pytest | High | Medium | Port Nūs tests alongside code; add integration tests for the bridge |
| Uncommitted working tree lost during the port | Medium | High | Freeze + commit the existing probe work first (with authorization) |

---

## 12. Non-goals for v1

- React rewrite of the renderer.
- Hosted account system, subscription billing, or NICO Cloud.
- Relay-based sync for devices that are never online together.
- Linux Wayland overlay support.
- Replacing NICO's Tauri dashboard.
- Encrypting the local database (SQLCipher) — a later, separate decision.
- Porting the Knot's 3D identity or the founder harness.
