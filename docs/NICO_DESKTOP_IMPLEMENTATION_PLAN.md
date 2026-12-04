# NICO Desktop Implementation Plan

**Status:** plan only — **no implementation starts until this and `NICO_DESKTOP_ARCHITECTURE.md` are reviewed.**
**Depends on:** `NICO_DESKTOP_INTEGRATION_AUDIT.md`, `NICO_DESKTOP_FEATURE_MATRIX.md`
**Branch policy:** work continues on `feature/nico-complete-remediation`; nothing is committed without explicit authorization.

---

## 0. Preconditions

| # | Precondition | Why |
|---|---|---|
| 1 | Review this plan and the architecture | The brief requires it |
| 2 | Decide the uncommitted probe work (`uia.py`, `uia_probe.ps1`, `test_uia.py`, plus 16 modified files) | The port touches the same tree; losing it is unacceptable |
| 3 | Confirm the shell decision (Electron, Tauri frozen) | Every other task depends on it |
| 4 | Confirm the licence/brand approach (MIT notices retained, Nūs marks removed) | Blocks the first public build |
| 5 | Signing credentials identified (Windows cert; Apple Developer ID) | Blocks "installer readiness", not development |

**Nothing in this plan begins before 1–4.**

---

## 1. Phases at a glance

```text
  0  Freeze & baseline         ── no code, record the starting point
  1  Shell skeleton            ── Electron app dir, builds, branded NICO
  2  Backend bridge            ── spawn nico serve, token, IPC proxy, readiness
  3  Domain store + UI port    ── sql.js import, Today/Review/Map, context block
  4  Overlay + guide           ── strand, probe, pointing, walkthroughs
  5  Device identity           ── pairing + fingerprints + registry
  6  Sync (optional module)    ── ops, HLC, encryption, conflicts
  7  Packaging                 ── NSIS/portable/DMG/AppImage/deb + signing
  8  Hardening & release       ── checklist, docs, tests, deprecation of Tauri updater
```

Each phase ends with a demoable artefact and an exit test that can fail. No phase starts before the previous exit test passes.

---

## 2. Phase detail

### Phase 0 — Freeze and baseline (no code)

**Do:** record the current state so the port can be measured and rolled back.

- Inventory the uncommitted tree; decide (with authorization) whether to commit it as a checkpoint.
- Record NICO's current test baseline: `pytest tests/nico -q`, plus the broader suite's pass count.
- Record Nūs's baseline: `npm test` in a scratch clone.
- Write `docs/adr/0001-desktop-shell.md`.

**Exit:** a baseline file exists with exact counts and the ADR is ready for review.
**Files:** `docs/adr/0001-desktop-shell.md` (new).

---

### Phase 1 — Shell skeleton

**Do:** create the Electron app that builds and runs, with NICO branding and nothing else.

- Copy the *structure* (not the branding) of Nūs: `src/main.js`, `preload.js`, `renderer/`.
- Rename: product "NICO", appId `com.nico.desktop`, protocol `nico://`, window titles, tray tooltip, menu strings.
- Remove: Supabase auth, Stripe/licence gates, telemetry, founder flags (`NUS_FOUNDER`), Nūs icons.
- Keep: window/tray/shortcut scaffolding, `secrets.js` shell, the durability helpers from `db.js` (unused until phase 3).
- Add a "backend not running" state in the UI from day one.

**Exit:** `npm start` opens a NICO-branded window; no network calls; no Nūs strings (`grep -ri "nus\|nūs"` returns only licence/provenance notes).
**Files (new):** `desktop/electron/package.json`, `desktop/electron/src/main.js`, `src/preload.js`, `src/windows/{main,overlay}.js`, `src/tray.js`, `src/shortcuts.js`, `renderer/index.html`, `renderer/app.js`, `renderer/styles.css`.

---

### Phase 2 — Backend bridge

**Do:** make the desktop a client of NICO.

- Spawn `nico serve --port 0` as a child; read the bound port; generate the session token per launch.
- Poll `/health` with a bounded timeout; stream child stderr to a rotating log; expose "Open logs".
- Implement the IPC proxy: one handler per endpoint, payload validation, `Authorization` added in main only.
- Wire `/v1/chat/completions` streaming into the existing chat pane; approvals from `GET /v1/approvals/pending` into the existing "Yes / Not now" UI.
- Add the readiness/backoff state machine and a clear failure panel.

**Exit:** a chat turn completes end-to-end through the sidecar; killing the child shows the failure panel within 5 s; no token appears in renderer memory (assert in a test).
**Files (new):** `desktop/electron/src/bridge/{server.js,nico-client.js,session.js,log.js}`, `desktop/electron/test/bridge.test.js`.
**Files (modified):** `desktop/electron/src/main.js`, `renderer/app.js`.
**Python side:** none required — the token arrives via `OPENJARVIS_API_KEY`.

> If a Python change turns out to be necessary (e.g. printing the bound port), it goes in `src/openjarvis/server/daemon.py` and `src/openjarvis/cli/__init__.py`, with a test in `tests/nico/`.

---

### Phase 3 — Domain store and UI port

**Do:** bring Nūs's academic product across intact.

- Port `db.js` to `desktop/electron/src/db/`, renamed `nico.db`, keeping atomic persist, `.bak`, generation counter and recovery.
- Import path: open `nus.db` read-only, verify, copy, strip Nūs-only tables, rewrite paths, atomic swap.
- Port the dashboard views (Today / Review / Map / Calendar) and their IPC handlers.
- Add the bounded desktop context block (≤ 4 KB) to chat turns.
- Replace `decomposeTask` templates with a planner call, or label them "checklist" — never "smart".

**Exit:** an imported Nūs database renders the same Today list; a chat turn with "what's due this week" answers from the context block; a corrupted DB recovers via the `.bak` path (test).
**Files (new):** `desktop/electron/src/db/{index.js,schema.js,migrate.js,import-nus.js}`, `renderer/views/*`.
**Files (modified):** `src/bridge/nico-client.js` (context block), `renderer/app.js`.
**Tests:** `desktop/electron/test/{db,import-context}.test.js`.

---

### Phase 4 — Overlay and guide

**Do:** port the Companion, minus its identity.

- Overlay window: transparent, frameless, `skipTaskbar`, work-area bounds, click-through, capture protection, topmost guard — Nūs's code, renamed.
- Strand renderer: port geometry, drop `knot3d.js`, draw a NICO marker.
- Probe: use the read-only `nico/uia_probe.ps1` already in the tree (phase 1 of the earlier port plan) instead of Nūs's sidecar; add a persistent mode only if latency demands it.
- Guide state machine + pointing contract + reconcile + sensitive refusal + click hash: port as pure modules with tests first.
- Walkthroughs: `walkthroughs.json` under userData, 2-miss retirement.
- Clicks: **never** executed by the renderer; each guided action is a `desktop_mouse`/`desktop_keys` tool call through the gateway.

**Exit:** a 3-step guide runs on Notepad; a refused target produces "I couldn't find it" and no thread; a kept walkthrough replays with zero model calls; a password field is refused before any upload; DPI 100% and 150% both land correctly.
**Files (new):** `desktop/electron/src/overlay/{window.js,strand.js}`, `src/guide/{session.js,pointing.js,verify.js,sensitive.js,walkthroughs.js}`, `test/guide/*.test.js`.
**Files (modified):** `src/shortcuts.js`, `src/main.js`.

---

### Phase 5 — Device identity

**Do:** make a second device a first-class, revocable peer.

- Keypairs (X25519 + Ed25519) in the OS keychain.
- Pairing: reuse NICO's 12-char code contract (SHA-256 digest, 1 h TTL, 8 failures → 5 min lockout) on the desktop side; show a 6-digit fingerprint on both screens.
- Registry: extend NICO's `DeviceRegistry` semantics to desktops (label, digest, TTL 30 days, per-device revocation).
- CLI surface: `nico remote devices issue|list|revoke` already exists; add a desktop label convention rather than new commands.

**Exit:** a second desktop pairs, appears in `devices list`, and is revoked without touching the first; a wrong code fails closed and locks out; a mismatched fingerprint aborts pairing.
**Files (new):** `desktop/electron/src/identity/{keys.js,pairing.js,registry-client.js}`, `test/identity/*.test.js`.
**Files (modified):** `src/openjarvis/nico/remote.py` only if a desktop-specific label is needed (with `tests/nico/test_remote.py` updated).

---

### Phase 6 — Sync (behind a flag)

**Do:** optional, encrypted, peer-first sync.

- Operation log with HLC timestamps, field-level LWW, set union, tombstones.
- Conflict prompts for `score_pct` / `weight_pct`.
- AES-256-GCM payloads; account data key wrapped per device; 24-word recovery phrase shown once.
- Transport: HTTPS over the tailnet with device tokens; LAN requires the existing opt-in.
- Outbox generalised from `nus-outbox.js`.

**Exit:** two devices edit different fields of one task offline and merge cleanly; concurrent grade edits produce a review item; a revoked device cannot push; relay is absent and the app still syncs over the tailnet.
**Files (new):** `desktop/electron/src/sync/{ops.js,hlc.js,merge.js,crypto.js,transport.js,outbox.js}`, `test/sync/*.test.js`.
**Flag:** `settings.sync.enabled = false` by default.

---

### Phase 7 — Packaging

**Do:** ship installers, not archives.

- Port `electron-builder.config.js`; rename artefacts (`NICO-Setup.exe`, `NICO-Portable.exe`, `NICO-arm64.dmg`).
- Add the engine bootstrap step to the first run (detect `nico`, offer `deploy/windows/nico-install.ps1`).
- macOS: sign nested binaries (whisper, python) → hardened runtime → notarize; keep the ad-hoc path for unsigned builds.
- Linux: AppImage + `.deb`; detect Wayland and disable the overlay with an explanation.
- CI matrix: `windows-latest`, `macos-14` (arm64 + x64), `ubuntu-22.04`.
- Disable the Tauri updater in the same release.

**Exit:** a clean Windows VM installs and runs; the portable build leaves no data beside the exe; the macOS DMG passes Gatekeeper on a fresh account; the AppImage launches on X11; `electron-updater` finds a newer version from the release feed.
**Files (new):** `desktop/electron/electron-builder.config.js`, `.github/workflows/desktop-build.yml`, `desktop/electron/build/*` (icons, entitlements).
**Files (modified):** `frontend/src-tauri/tauri.conf.json` (updater off), `docs/NICO_ARCHITECTURE.md` (desktop section).

---

### Phase 8 — Hardening and release

**Do:** prove the security claims or drop them.

- Walk §10 of the architecture as a checklist, with a test or a manual step per line.
- Add integration tests: bridge auth, IPC validation, redaction, capture opt-in.
- Update user docs: what is local, what leaves the machine, what sync does and does not encrypt.
- Deprecation note for the Tauri dashboard (console only).

**Exit:** checklist signed off; the phrasing of every privacy claim matches the code; `pytest tests/nico` and the JS suites are green; no Nūs branding remains in a shipped artefact.
**Files (modified):** `README.md`, `docs/NICO_ARCHITECTURE.md`, `docs/NICO_TEST_REPORT.md`.

---

## 3. Test strategy

| Layer | Tool | What it must prove |
|---|---|---|
| Guide logic | `node --test` | pointing gates, reconcile, sensitive refusal, click hash, walkthrough retirement |
| Bridge | `node --test` | token never leaves main, readiness timeout, IPC payload rejection |
| DB | `node --test` | import, corrupt-file recovery, atomic swap, storage cap |
| Sync | `node --test` | merge determinism, HLC ordering, revocation, conflict detection |
| Python | `pytest tests/nico` | gateway, desktop tools, device registry — unchanged and still green |
| Packaging | CI smoke | installer runs, portable writes to userData, DMG notarizes, AppImage launches |

Rule: **no claim in the docs without a test or a manual step that produced it.** The current session already had to correct one such claim (guide capture resolution), so this is a real risk, not a formality.

---

## 4. Rollback

| Phase | Rollback |
|---|---|
| 1–2 | Delete `desktop/electron/`; NICO is untouched (Python changes are additive) |
| 3 | Keep the Nūs DB importer read-only; the source file is never modified |
| 4 | Shortcut and overlay registration are reversible from settings; panic chord always works |
| 5 | `nico remote devices revoke` per device; no server state to clean |
| 6 | Flag off; ciphertext is inert without the key |
| 7 | Previous release stays downloadable; the Tauri updater remains off but the app keeps working |

---

## 5. Files expected to change

### New

```text
docs/NICO_DESKTOP_INTEGRATION_AUDIT.md          ← written
docs/NICO_DESKTOP_ARCHITECTURE.md               ← written
docs/NICO_DESKTOP_FEATURE_MATRIX.md             ← written
docs/NICO_DESKTOP_IMPLEMENTATION_PLAN.md        ← this file
docs/adr/0001-desktop-shell.md

desktop/electron/package.json
desktop/electron/electron-builder.config.js
desktop/electron/src/main.js
desktop/electron/src/preload.js
desktop/electron/src/windows/main.js
desktop/electron/src/windows/overlay.js
desktop/electron/src/tray.js
desktop/electron/src/shortcuts.js
desktop/electron/src/bridge/server.js
desktop/electron/src/bridge/nico-client.js
desktop/electron/src/bridge/session.js
desktop/electron/src/bridge/log.js
desktop/electron/src/db/index.js
desktop/electron/src/db/schema.js
desktop/electron/src/db/migrate.js
desktop/electron/src/db/import-nus.js
desktop/electron/src/overlay/strand.js
desktop/electron/src/guide/session.js
desktop/electron/src/guide/pointing.js
desktop/electron/src/guide/verify.js
desktop/electron/src/guide/sensitive.js
desktop/electron/src/guide/walkthroughs.js
desktop/electron/src/identity/keys.js
desktop/electron/src/identity/pairing.js
desktop/electron/src/identity/registry-client.js
desktop/electron/src/sync/ops.js
desktop/electron/src/sync/hlc.js
desktop/electron/src/sync/merge.js
desktop/electron/src/sync/crypto.js
desktop/electron/src/sync/transport.js
desktop/electron/src/sync/outbox.js
desktop/electron/renderer/index.html
desktop/electron/renderer/app.js
desktop/electron/renderer/styles.css
desktop/electron/renderer/views/*.js
desktop/electron/test/*.test.js
desktop/electron/build/icon.ico
desktop/electron/build/icon.png
desktop/electron/build/entitlements.plist
.github/workflows/desktop-build.yml
```

### Modified

```text
frontend/src-tauri/tauri.conf.json      updater disabled at cutover, product copy
docs/NICO_ARCHITECTURE.md               desktop section, shell decision
docs/NICO_TEST_REPORT.md                desktop suites recorded
README.md                               install/run instructions for the desktop app
.gitignore                              desktop/electron/node_modules, dist
pyproject.toml                          only if the desktop ships inside the wheel (it should not)
```

### Deliberately untouched

```text
src/openjarvis/security/permission_gateway.py   policy stays as-is
src/openjarvis/tools/desktop.py                 tools stay as-is
src/openjarvis/nico/{mobile,remote}.py          extended only if a desktop label is needed
src/openjarvis/server/*                         no new routes in v1
tests/nico/*                                    untouched except new tests
```

---

## 6. Effort

Assuming one experienced developer with both codebases open:

| Phase | Effort | Confidence |
|---|---|---|
| 0 Freeze | 0.5 day | high |
| 1 Skeleton | 3–4 days | high |
| 2 Bridge | 4–5 days | medium |
| 3 Domain + UI | 8–10 days | medium |
| 4 Overlay + guide | 12–15 days | low — the only genuinely novel work |
| 5 Identity | 5–6 days | medium |
| 6 Sync | 10–14 days | low — crypto and merge semantics |
| 7 Packaging | 6–8 days | medium — signing/notarization is the wildcard |
| 8 Hardening | 4–5 days | medium |

**≈ 8–10 weeks** for one developer, with phase 4 and phase 6 carrying the uncertainty.

---

## 7. Open questions for the reviewer

1. **Shell:** accept Electron as the product and freeze Tauri to a console client? (Architecture §3)
2. **Accounts:** is a strictly owner-keypair identity acceptable, or does the product need real accounts? This decides whether phase 5/6 is 15 days or 40.
3. **Sync scope:** tailnet peer sync only, or is a relay required in v1?
4. **Nūs academic features:** are courses/GPA/syllabus in scope for NICO Desktop at all, or is the Companion the only thing worth taking? Dropping them removes ~30% of phase 3.
5. **Branding:** is "NICO Desktop" the product name, and is the Nūs visual language being retired entirely? (MIT covers code, not marks.)
6. **Existing uncommitted work:** commit the probe as a checkpoint before the port begins?

---

## 8. Definition of done

- A user installs NICO Desktop on Windows, macOS or Linux, gets a working local assistant with no account, and can point at a control on screen and be guided through it.
- Every action on the machine is still a gateway-approved tool call with an audit trail.
- A second device can be paired, used offline, synced optionally with encrypted payloads, and revoked.
- `pytest tests/nico` and the desktop JS suites are green; packaging is signed or the limitation is stated in the release notes.
- No Nūs branding, no Supabase/Stripe dependency, and the MIT provenance recorded in the files that were ported.
