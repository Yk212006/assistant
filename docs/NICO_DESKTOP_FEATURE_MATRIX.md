# NICO Desktop Feature Matrix

**Status:** audit artefact — planning input, not a commitment.
**Companions:** `NICO_DESKTOP_INTEGRATION_AUDIT.md`, `NICO_DESKTOP_ARCHITECTURE.md`, `NICO_DESKTOP_IMPLEMENTATION_PLAN.md`

## How to read this

| Verdict | Meaning |
|---|---|
| **Reuse** | Move or link the code almost as-is. |
| **Adapter** | Keep the logic, change the boundary (IPC → HTTP, sql.js → NICO store, provider → gateway). |
| **Replace** | The Nūs behaviour cannot survive NICO's policy or architecture; build the NICO-native version. |
| **Drop** | Actively remove: wrong product, wrong licence, or an unsupported claim. |
| **Build** | New subsystem; neither project has it. |

Effort is relative (S ≈ days, M ≈ 1–2 weeks, L ≈ 3+ weeks) for one experienced developer with both codebases open.

---

## 1. Shell and OS integration

| Capability | Nūs today | NICO today | Verdict | Effort | Notes |
|---|---|---|---|---|---|
| Desktop shell | Electron 43, one main process, two windows | Tauri 2, one 1280×800 window | **Adapter** | L | One shell must win; see architecture §3 |
| Screen-wide overlay window | Transparent, frameless, `skipTaskbar`, `alwaysOnTop`, work-area bounds, click-through via IPC | macOS-only `NSPanel` chat overlay; Windows none | **Reuse** (Electron) | M | This is the single most valuable Nūs asset |
| Click-through + keyboard focus handoff | `setIgnoreMouseEvents(forward)` + cursor polling on Windows | none | **Reuse** | S | Windows quirk is already solved and documented |
| Capture exclusion | `setContentProtection` | none | **Reuse** | S | Keep the `NUS_NO_PROTECT` escape hatch, renamed |
| Global shortcuts | 5 chords, reserved set, failure reporting | Tauri global-shortcut plugin, partial | **Adapter** | S | Names and defaults must change (`Ctrl+Shift+T` etc. are NICO's to choose) |
| Tray + hide/show + panic | Tray menu, 3 visibility levels, panic chord | Tauri tray, simpler | **Reuse** | S | Panic behaviour is a NICO requirement, not a nicety |
| Topmost re-assertion after fullscreen apps | `reassertTopmost` guard | none | **Reuse** | S | Windows strips `WS_EX_TOPMOST`; the guard is the fix |
| Deep links / protocol | `nus-desktop://` | `openjarvis://` | **Replace** | S | One scheme; `nico://` |
| Native macOS overlay panel | n/a | `NSPanel` + `WKWebView` in Rust | **Keep** as-is | — | Not in scope for v1; do not regress |

## 2. Intelligence and orchestration

| Capability | Nūs today | NICO today | Verdict | Effort | Notes |
|---|---|---|---|---|---|
| Chat / ask | Direct provider SDK calls from main process | `POST /v1/chat/completions`, agents, engines | **Replace** | M | Renderer talks to NICO; no provider key in Electron |
| Model choice | Per-provider key, pinned guide model | Engine selection, memory guard, no cloud fallback under `local_only` | **Replace** | S | NICO's rule wins |
| Multi-step planning | none | `nico/planner.py` validated plans (12-step ceiling) | **Reuse** | — | New capability for the desktop UI |
| Scheduled autonomy | `automations` table, daily/weekly only | `nico/autonomy.py` + scheduler, quiet hours, approval pauses | **Adapter** | M | Nūs UI can drive NICO's scheduler; drop its own runner |
| Proactive nudges | Plan events + apps with kept walkthroughs, 1/20 min | `proactive/`, `briefing` | **Adapter** | S | Nūs's trigger logic is better; NICO's delivery is safer |
| Tool execution | none (renderer asks main process) | `ToolExecutor` + gateway + audit | **Reuse** | — | Must be the only path |
| Injection defence | none | scan + fence on `is_local = False` | **Reuse** | — | Screen/UI text is untrusted input |
| Learn-once walkthroughs | `walkthroughs.json`, replay by control name | none | **Build** (port) | M | Phase 3 of the earlier port plan |
| Point-at-anything | `Ctrl+Shift+T` + UIA probe + strand | read-only UIA probe (uncommitted, today) | **Adapter** | L | Probe exists; pointing contract and overlay annotation do not |

## 3. Academic domain (Nūs's actual product)

| Capability | Nūs today | NICO today | Verdict | Effort | Notes |
|---|---|---|---|---|---|
| Courses / grade weights / assignments | 3 tables + GPA projection | none | **Reuse** (local store) | M | Keep schema; move behind a NICO-owned local DB service |
| Syllabus import | PDF/DOCX → model extraction → confirm → save | none | **Adapter** | M | Extraction must call NICO, not Anthropic directly |
| Today / Review / Map views | 180 KB `app.js` | none | **Reuse** | M | Port renderer; re-point IPC to HTTP |
| Task decomposition | Keyword templates, 5 fixed steps | planner (general) | **Replace** | S | Templates are worse than a planner call, and dishonest to call "smart" |
| Reminders | `reminders` table + local firing | scheduler | **Adapter** | S | One scheduler, not two |
| `.ics` import | `parseIcs` | none | **Reuse** | S | Small, dependency-free, worth keeping |
| Google Calendar sync | `needs_credentials` placeholder | Google Calendar tools (read/respond) | **Replace** | M | Use NICO's existing OAuth + tools; do not build a second client |
| Email drafting | Outlook Graph, read + optional send | Gmail search/archive/trash via NICO tools | **Adapter** | M | NICO's gateway owns sending; keep the draft UX |
| Outlook / Microsoft Graph | full PKCE client | none | **Keep behind an adapter** | M | Second email provider only if users need it; each provider is a security surface |
| Students billing (Stripe + Supabase) | Pro $9.99, entitlements | none | **Drop for NICO Desktop** | — | Rule 1 of the brief: NICO has no accounts; see architecture §7 for the decision this forces |

## 4. Companion / Knot

| Capability | Nūs today | NICO today | Verdict | Effort | Notes |
|---|---|---|---|---|---|
| Knot 3D mark | `knot3d.js`, 28 KB sprite material | none | **Drop** | — | Nūs brand; NICO needs a marker, not a ribbon |
| Strand canvas | Bézier thread, ring, pulses, reduced motion | none | **Adapter** | M | Geometry ports; rename to NICO visuals |
| Guide state machine | `idle→reading→unwinding→pointing→winding` | none | **Build** (port) | L | Pure logic, no Electron in it |
| Pointing contract | strict JSON, confidence floors, bbox area cap | none | **Build** (port) | M | The core reliability idea |
| Reconcile / verify | element rect wins, IoU, token overlap | none | **Build** (port) | M | Pure functions, easy to test |
| Sensitive-field refusal | password/card/SSN/OTP regex | file/credential policy, no UI-field rule | **Build** (port) | S | Enforce locally *and* keep the gateway |
| Click verification | 16×16 mean hash, 6-bit hamming | none | **Build** (port) | S | Cheap, catches dead clicks |
| Listening (mic + loopback) | dual channel, per-channel transcript | faster-whisper, single channel | **Adapter** | M | Loopback capture is new on the NICO side |
| Local whisper STT | `whisper.cpp` binary + downloaded model | faster-whisper (Python) | **Replace** | S | One STT stack; NICO's |
| Push-to-talk | chord + probe key-up | `ctrl+alt+n` hold | **Reuse** (NICO) | — | Already implemented |
| Founder harness | fake 3-step guide | none | **Drop** | — | Internal tooling |

## 5. Data, identity, sync

| Capability | Nūs today | NICO today | Verdict | Effort | Notes |
|---|---|---|---|---|---|
| Local database | `sql.js` in `nus.db`, atomic persist, recovery | per-concern SQLite stores | **Reuse** (as a NICO-owned store) | M | Keep the durability work; do not merge into NICO's stores |
| Schema for the domain | 14 tables | none | **Reuse** | — | |
| Content storage | files under `source-content/`, 512 MB cap | `security.allowed_dirs` | **Adapter** | S | NICO's path policy must apply |
| Encrypted local secrets | OS keychain (`secrets.js`) | config + keyring | **Replace** | S | One secret store |
| User accounts | Supabase | none (single-owner) | **Build or drop** | L | The central product decision |
| Per-device tokens | `devices` table, no client | `DeviceRegistry`, SHA-256, 30-day TTL, revocable | **Reuse** (NICO) | — | Extend to desktops |
| Device pairing UX | none | 12-char code, TTL 1 h, lockout | **Reuse** (NICO) | S | Same flow for a second desktop |
| Sync | none | none | **Build** | L | Optional, encrypted, last-writer-wins per field |
| Conflict resolution | none | none | **Build** | M | Op log + HLC + tombstones |
| Offline queue | `nus-outbox.js` (events) | none | **Adapter** | M | Generalise to a sync outbox |

## 6. Packaging, update, release

| Capability | Nūs today | NICO today | Verdict | Effort | Notes |
|---|---|---|---|---|---|
| Windows installer | NSIS one-click, per-user | per-user PowerShell bootstrap (no admin) | **Reuse** (Nūs) | S | Keep NSIS; call the bootstrap for the Python side |
| Windows portable | `portable` x64 | none | **Reuse** | S | Data dir must be userData, never beside the exe |
| macOS DMG | arm64 + x64, ad-hoc or notarized | Tauri bundle | **Reuse** (Nūs) | M | Needs Apple credentials for a real release |
| Linux package | none | Tauri deb/AppImage possible | **Build** | M | No Nūs Linux target exists; Wayland global shortcuts are a blocker |
| Auto-update | electron-updater, GitHub feed | Tauri updater | **Replace** (one feed) | M | Two updaters cannot coexist |
| Code signing | Azure Trusted Signing or PFX, env-driven | Tauri signing keys | **Adapter** | M | Pick one; the config is already env-gated |
| Release checks | package byte-comparison + security scan scripts | `dist:check` equivalents | **Reuse** | S | The stale-build bug is why this exists |
| Protocol handler | `nus-desktop://` | `openjarvis://` | **Replace** | S | |

## 7. Security and privacy deltas

| Concern | Nūs | NICO | Integration rule |
|---|---|---|---|
| Tool execution | none; main process acts directly | gateway, tiers, approvals, audit | Every action goes through `ToolExecutor`; the renderer never gets an OS handle |
| Screen content | capture permitted for guide/selection | opt-in `screen_awareness` + gateway decision | NICO's opt-in wins; capture is a medium-risk action each time |
| Credentials | provider keys in keychain | config + keyring, no cloud under `local_only` | No provider keys in the renderer, ever |
| Telemetry | anonymous install events to Supabase | PostHog (optional), local-first | One opt-out, two destinations is a privacy bug |
| Network exposure | OAuth loopback only | API key, bind policy, Tailscale/LAN opt-in | Desktop must default to loopback |
| Untrusted text | prompts from screen | injection scan + fencing | Screen text is untrusted by definition |

---

## 8. Summary counts

| Verdict | Count | Weight |
|---|---|---|
| Reuse | 14 | mostly shell, packaging, domain store |
| Adapter | 13 | the bulk of the real work |
| Build | 9 | sync, guide port, accounts decision, Linux |
| Replace | 8 | intelligence, providers, auth, updaters |
| Drop | 3 | Knot art, founder harness, Stripe for desktop |

**The integration is roughly 40% reuse, 40% adapter, 20% new.** The 20% contains all the risk: accounts/sync, Linux, and the guide port.
