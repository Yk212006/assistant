# NICO Final Acceptance Report

Date: 2026-11-20
Branch: `feature/nico-complete-remediation`
Commit: `37385ad` — completion pass committed locally on `feature/nico-complete-remediation`;
**not pushed**, not installed, not activated
Host: Windows 11 laptop, 16 GB RAM class, CPU inference, `.venv` Python 3.11.9

## Verdict

The audited remediation phases are implemented, integrated and tested to the
limit of what this machine can prove without external accounts, hardware or a
phone. **NICO is not declared "finished" in the sense of fully live-verified**:
nine areas still need an account, hardware or a reboot/soak window, and they are
listed explicitly below. Nothing in that list is presented as working.

Measured proof:

```
./.venv/Scripts/python.exe -m pytest tests/nico -q -m "not live and not cloud and not hub"
1139 passed, 4 skipped in 134.55s
```

The nine audited suites together: **5810 passed, 126 skipped, 5 deselected,
0 failed** (2026-11-22, after the Rust `shell_exec` parity fix, the deterministic
pruning tests and the orphan-archive cleanup; see `NICO_RUST_BACKEND.md` and
`NICO_TEST_REPORT.md`). `tests/memory` is **260 passed, 9 skipped** and
`tests/core` is **328 passed, 2 skipped, 0 failed**. The earlier same-day 5779
passed / 129 skipped result (after the BM25 bindings, with four Rust
`shell_exec` skips still open), the same-day 5755 passed / 134 skipped result
(before those bindings), the 5577 passed / 312 skipped result from 2026-11-21 and
the 2026-11-20 measurement below are kept as history.

`ruff check` and `ruff format --check` are clean across
`nico/`, `tools/`, `cli/`, `security/` and `tests/nico`.

These counts measure **automated verification** only. They are not live
integration acceptance and not launch readiness: an account, phone, hardware or
public-exposure check that has not run is listed as blocked below and is never
counted as a pass. Capability IDs and the requirement mapping are in
`NICO_REQUIREMENTS_TRACEABILITY.md`; security settings are in
`NICO_SECURITY_DEFAULTS.md`; the native extension contract is in
`NICO_RUST_BACKEND.md`.

Baseline before this work was 651 passed / 3 skipped. No existing test was
deleted, weakened or skipped.

## What is genuinely working now

| Capability | Status | Proof |
|---|---|---|
| Desktop clipboard, process list, window list, installed-app index | **LIVE VERIFIED** | Real Win32 run: clipboard round-trip, 276 processes, 4 windows, 142 apps |
| Desktop keyboard, mouse and window control | **LIVE VERIFIED** | Real Notepad round-trip: focus verified, 22 characters typed, `Ctrl+A/C/S`, saved file matched exactly, cursor move/scroll, window closed; 18 tests |
| Desktop file search/read/write/copy/move/rename/guarded delete | **PASS** | Containment tests; delete default-off and CRITICAL |
| Provider repair, model selection and resource monitoring | **LIVE VERIFIED** | Repaired `llamacpp` → Ollama with a timestamped backup; status healthy; real `qwen2.5:3b` reply through `nico ask`; selection refused the 12B model on measured memory without switching |
| Server daemon start/stop/status and crash recovery | **LIVE VERIFIED** | Server answered `/health` 200; a killed daemon was restarted by `nico watchdog` in 20 s (also on a non-default port); the detached watchdog registers its own PID, the logon task supervises instead of serving, and a spent restart stays spent across watchdog restarts; 37 tests |
| RBAC roles, inheritance, revocation, lockdown, audit | **LIVE VERIFIED** (policy) / **PASS** (enforcement) | Real policy file read; 14 tests; gateway enforcement before approval |
| Global push-to-talk hotkey (Ctrl+Alt+N) | **LIVE VERIFIED** (message path) | Real `RegisterHotKey` + posted `WM_HOTKEY` round trip, release and re-register; a chord owned elsewhere is reported, never silently downgraded; 12 tests. Not run: a physical key press starting a recording |
| Semantic (embedding) memory recall | **LIVE VERIFIED** (local vectors) / **PASS** (Ollama client, stub-tested) | Real 384-d MiniLM vectors on CPU: paraphrase 0.549 vs unrelated 0.275, where lexical ties both at 0.250; this Ollama build serves no embeddings (501), so that client is stub-tested only; 31 tests |
| Native Rust memory backend (`openjarvis_rust`) | **BUILT + TESTED (local)** | Rust 1.89.0 + MSVC 14.44 built the PyO3 extension into `.venv` (2026-11-22); 260 memory tests pass, 9 skip for optional third-party backends only; `BM25Memory.delete()`/`clear()` are exposed and covered; nine suites 5810 passed. Not a NICO activation |
| Rust `shell_exec` execution parity | **PASS (local)** | Bounded 1-300 s timeout that terminates the process tree, allowlisted child environment, validated `env_passthrough`, 100 KB per-stream truncation and the real exit status across the PyO3 boundary; `cargo test -p openjarvis-tools shell` 14 passed, `tests/tools/test_shell_exec.py` 40 passed / 0 skipped (4 of them previously skipped). Authorization, approval and audit remain in the Python gateway before the backend is reached. Not exercised on POSIX or macOS in this pass |
| Audit pruning determinism and crash recovery | **PASS (local)** | Forced winner/loser ordering across two OS processes for both roles (same prefix and overlapping prefixes), plus an OS-level lease that lets cleanup prove an abandoned archive temporary is dead: 6 deterministic pruning tests and 6 cleanup tests pass, 1 skips because this host cannot create symlinks. Not an independent review |
| Credential file privacy (`credentials.toml`) | **PASS (platform-specific)** | POSIX: mode `0o600`. Windows: DACL rewritten to a single full-control ACE for the current user SID with no broad principals — verified by reading the ACL back, not inferred from mode bits; `tests/core` 328 passed, 2 skipped, 0 failed |
| Multi-step task planning with dependencies, approvals and cancellation | **LIVE VERIFIED** (decomposition/execution) / **PASS** (checkpoint, cancel paths) | Real `qwen2.5:3b` decomposition of "calculate 12*12, then add 1" ran as two dependent `calculator` steps through the gateway: `144.0` → `145.0`; plan files and `--dry-run` verified; a plan naming an unavailable tool is refused before dispatch; 39 tests cover declined/absent checkpoints, mid-run cancel, retries and dependency failure. Not run live: a hand-declined checkpoint, Ctrl+C, agent steps |
| Browser downloads and uploads | **PASS** | 9 new tests; download denied by default, upload fail-closed |
| Google writes (Gmail/Calendar/Drive/Tasks) | **ACCOUNT REQUIRED** | 13 new + 23 existing tests; OAuth consent missing |
| GitHub repo/branch/commit/PR/review/delete | **ACCOUNT REQUIRED** | 7 new + 38 existing tests; token and throwaway repo missing |
| WhatsApp voice notes + durable dedupe | **ACCOUNT REQUIRED** | 7 new tests; no linked phone |
| Hourly 08:00–00:00 briefings with quiet hours | **PASS** (build/schedule) | 10 tests; real status command; WhatsApp delivery needs a contact |
| Mobile PWA backend (auth, chat, dashboard, history) | **LIVE VERIFIED** (web leg) | Real server: 401 unauthenticated, 403 foreign Origin, dashboard with 11 health checks, `qwen2.5:3b` reply `PWA OK`, saved history; 3 tests |
| HTTPS mobile transport | **LIVE VERIFIED** (test harness) | Real TLS `/healthz` request in `test_tls.py` |
| Scheduled backups, verify, rotation | **PASS** | 11 tests; pre-existing live AES/DPAPI restore unchanged |
| Power/UPS evaluation and SQLite checkpoint | **LIVE VERIFIED** (battery) / **HARDWARE REQUIRED** (UPS) | Live `AC 94%` via WMI; dry-run shutdown default |
| Home Assistant automation CRUD | **HARDWARE REQUIRED** | 7 new tests incl. shell/restart refusal; no instance |
| Shopping wishlist, price history, cart preparation | **ACCOUNT REQUIRED** | 9 tests; no checkout tool exists by design |

## Honest gap list (cannot be closed from this session)

| # | Gap | Exact dependency |
|---|---|---|
| 1 | Google live write/delivery proof | Google Cloud OAuth client + consent for this host |
| 2 | GitHub live branch/PR proof | Token with repo scope + a disposable repository |
| 3 | WhatsApp live messaging and voice notes | A phone that can link the NICO WhatsApp account (QR) |
| 4 | Home Assistant live automation apply | Reachable authorized HA base URL + long-lived token |
| 5 | Shopping live price/cart | Amazon PA-API or Flipkart affiliate credentials |
| 6 | UPS shutdown | UPS + vendor software + `nico.ups_shutdown_command` |
| 7 | External SSD backup rotation | Mounted SSD and `nico.backup_dir` |
| 8 | Tailscale remote path | Tailscale client joined to a tailnet |
| 9 | PWA install on iPhone/Android, cold boot, power-loss recovery, 24 h soak | Physical devices and a reboot/soak window |
| 10 | Telephony/SMS fallback | A compliant provider and explicit authorization; not implemented |
| 11 | Cloud model providers | Deliberately off (`local_only=true`), untested here |
| 12 | Marketplace order placement | No provider exposes a checkout API; cart plan stops at review |
| 13 | Native iOS/Android apps | Out of scope by requirement (PWA + WhatsApp only) |

Server crash recovery is no longer a gap: `nico watchdog` restarted a killed
daemon in 20 s on this machine (see `NICO_LIVE_VERIFICATION_REPORT.md`). Cold
boot and a multi-hour soak still need a reboot window.

## Acceptance criteria review

- Original working functionality intact: **yes** — baseline 651 tests still pass
  inside the 904.
- Partial features completed or given a real dependency: **yes** — Google,
  GitHub, WhatsApp, HA, shopping, desktop, browser, backups, TLS, RBAC.
- Missing features implemented or bounded with a verified limitation: **yes** —
  briefings, dashboard, price watch, automation CRUD, dashboard PWA surface.
- Desktop keyboard/mouse/clipboard: **all live verified** (clipboard round-trip;
  Notepad typing, shortcuts, save, cursor move, scroll and window close).
- App/process control: implemented and live read; launch/close tested offline.
- Browser uploads/downloads secure: **yes**, tests pass.
- Gmail/Calendar/Tasks live: **not verified** (account).
- GitHub repo/Git operations live: **not verified** (account).
- Shopping within supported limits: implemented up to cart review.
- Home Assistant discovery/automation live: **not verified** (hardware).
- WhatsApp messaging/voice live: **not verified** (account).
- PWA on both phone platforms: **not verified** (devices).
- PWA and WhatsApp share one backend: **yes** by construction and tests.
- Proactive notifications/briefing schedule: builder + scheduler pass; live
  delivery pending a WhatsApp contact.
- RBAC: pass.
- Encrypted remote transport: pass (self-signed; trust must be installed).
- Scheduled SSD backups and restore: mechanism pass, hardware pending.
- UPS: simulation + live battery pass, hardware pending.
- Windows startup/recovery: the opt-in logon **task** (`install apply
  --service`) now supervises through `nico watchdog`, and a killed daemon was
  restarted in 20 s with the spent budget carried across watchdog restarts.
  The lighter `--startup` Startup-folder shortcut launches the same
  `nico watchdog` supervisor (Windows `start` wrapper and the posix .desktop
  entry), so it heals too, and `nico install status` reports the live watchdog
  with its spent restart budget, so a dead supervisor no longer looks like a
  healthy install; cold boot and long soak still not run.
- Dashboard controls real functionality: yes, it reads the same live objects
  and adds no write path.
- Installer/update: existing tested installer/update paths; clean machine not
  rehearsed.
- No fake implementations counted as complete: **yes** — every "not verified"
  row says so.

## Configuration changes an operator must make

```toml
[nico]
# desktop input stays off until you want it
desktop_input_enabled = false
desktop_file_delete_enabled = false

# enforce roles once assignments exist
rbac_enforce = false

# 08:00–00:00 hourly briefings
briefing_enabled = false
briefing_start = "08:00"
briefing_end = "00:00"

# backups
backup_dir = "E:/nico-backups"
backup_interval_hours = 24

# UPS
ups_enabled = false
ups_dry_run = true
ups_shutdown_command = ""
```

Enabling `briefing_enabled` and delivering a briefing require
`whatsapp_allowlist` to contain an authorized contact; `deliver_whatsapp`
refuses to send otherwise.

## How to close the remaining gaps

1. The provider is already repaired and healthy here (`provider status` shows
   Ollama and `nico ask` answered with `qwen2.5:3b`). If the config is reset,
   `nico provider status` then `nico provider repair --apply` restores Ollama
   with a timestamped backup; nothing switches silently.
2. Connect Google: `nico connect gmail` (or the existing OAuth flow), then run
   Workflow D/E against your own account.
3. Provide a GitHub token and a throwaway repository, then run Workflow F; start
   with `github_create_branch` and stop before any merge.
4. Link WhatsApp with the QR flow and send one text plus one voice note.
5. Run `nico home setup --url http://homeassistant.local:8123` (the token is
   prompted without echo), list with `nico home automations`, save one test
   automation with `nico home automation-save <id> --config file.json`, then
   delete it with `nico home automation-delete <id>`.
6. Mount the SSD, set `backup_dir`, run `nico backup schedule` and
   `nico backup status`.
7. Install Tailscale, join the tailnet, then repeat Workflow J on a phone.
8. Install the generated certificate on the phone, then open the PWA over HTTPS
   and run Workflow A.

Until those runs happen, the correct status for those rows is ACCOUNT REQUIRED
or HARDWARE REQUIRED — not PASS.

## Fourth pass — independent review, POSIX status, archive inspection (2026-11-22)

| Item | Status |
|---|---|
| Audit retention correctness | **FIXED** — two confirmed defects, each with a regression test that fails against the previous code: a row could be deleted without ever being archived (timestamp selection, id-based delete), and a drained log could neither verify nor anchor its new records (rowid reuse below the anchor) |
| Interrupted-prune recovery | **HARDENED** — a delete now requires an archive that verifiably holds every row of the prefix, not just its last row; a temporary that vanishes mid-cleanup is no longer reported as a failure |
| Archive inspection | **ADDED** — `nico audit archives list` / `show` / `verify`, read-only (`mode=ro`), with record contents behind the new `audit:read` capability |
| POSIX shell termination | **BLOCKED / UNVERIFIED** — no WSL, no container runtime, no POSIX host; a Linux cross-check stops at `rusqlite`'s C build script (`x86_64-linux-gnu-gcc` missing). Never compiled, never run |
| Independent reviewer | still no second human reviewer; this pass is a review-first self-review with the findings listed explicitly |

Current measured state: nine audited suites **5848 passed, 126 skipped,
5 deselected, 0 failed** in 15:11; `tests/core` 328 passed / 2 skipped;
`cargo test -p openjarvis-tools shell` 14 passed; ruff, ruff format, clippy and
rustfmt all clean.

**Not production ready.** The POSIX shell path has never been compiled or run,
retention has not been exercised against a network filesystem or a real power
cut, and the cross-account credential ACL claim remains unverified.

## Fifth pass — retention diagnostics and health integration (2026-11-22)

| Item | Status |
|---|---|
| Held-back records are discoverable | **ADDED** — `nico audit status` and `nico audit held-back` report counts, row-id ranges, timestamps, age and the reason, in 8 distinct states; aggregate only unless `--records` is authorised |
| Health reports retention | **ADDED** — `nico health` and `jarvis doctor` share `retention_view()` from `security/audit_retention.py`; held-back rows on a valid chain are `warn`, a broken chain or missing/invalid archive is `fail`, no log or disabled retention is `skipped` |
| Diagnosing the audit log no longer writes to it | **FIXED** — `_check_nico_audit` used to construct `AuditLogger`, which creates tables and collapses duplicate anchors; it is now `mode=ro` |
| Duplicate chain formula | **REMOVED** — one `row_chain_hash()` shared by logging, live verification, archive verification and the diagnostic |
| Automatic correction of held-back rows | **DELIBERATELY ABSENT** — no timestamp rewrite, id reordering, deletion, hash/anchor change, forced archival, archive repair, temporary cleanup or verification bypass |
| Independent reviewer | still no second human reviewer. This pass is again a review-first self-review; the findings, the defect and its regression test are listed explicitly rather than summarised as "reviewed" |

Current measured state: nine audited suites **5895 passed, 126 skipped,
5 deselected, 0 failed** in 16:41; `tests/core` 328 passed / 2 skipped;
`cargo test -p openjarvis-tools shell` 14 passed; clippy exit 0 (one pre-existing
`nom` note); ruff and ruff format clean. `rustfmt --check` on `executor.rs`
reports pre-existing formatting diffs; no Rust file was touched in this pass.

Still **not production ready**, for the same reasons as the fourth pass: the
POSIX shell path has never been compiled or run, retention has not met a
network filesystem or a real power cut, and no second human has reviewed the
lease and retention protocol.

## Sixth pass — P0 POSIX shell execution (2026-11-22)

| Item | Status |
|---|---|
| POSIX termination depended on an external `kill` found through `PATH` | **FIXED** — `kill(2)` through `libc`; regression test `a_shadowed_kill_on_path_does_not_weaken_termination` |
| No graceful step before forced termination | **ADDED** — `SIGTERM` to the group, a bounded 500 ms grace, then `SIGKILL` |
| Descendants could outlive a timeout when `try_wait` itself failed | **FIXED** — that error path now calls `terminate_tree` |
| Unbounded `Child::wait()` on the timeout path | **REMOVED** — bounded `reap` (5 s) |
| POSIX test suite | **ADDED, NOT EXECUTED** — 13 `#[cfg(unix)]` tests; the first run is the new CI job |
| Linux CI | **ADDED, NOT TRIGGERED** — `posix-shell` job in `.github/workflows/ci.yml` |
| Windows process-tree behaviour | **PRESERVED** — `taskkill /F /T /PID` unchanged; 15 Rust shell tests and 41 Python `shell_exec` tests pass |
| P0 closure | **PENDING** — no POSIX shell code has ever executed |

Measured on this host (Windows 11, Rust 1.89, Python 3.11.9):

- `cargo test -p openjarvis-tools --lib -- shell --nocapture`: **15 passed**,
  0 failed, 56 filtered out (3.98 s).
- `cargo test -p openjarvis-tools`: **71 passed**, 0 failed (the crate's whole
  suite, including the 15 shell tests).
- `pytest tests/tools/test_shell_exec.py -q`: **41 passed** (20.32 s).
- `cargo clippy -p openjarvis-tools --all-targets -- -D warnings`: exit 0
  (only the pre-existing `nom v1.2.4` future-incompat note).
- `rustfmt --edition 2021 --check crates/openjarvis-tools/src/builtin/shell.rs`:
  exit 0. The pre-existing formatting diffs in `executor.rs` are untouched.
- Wide Python regression (`tests/nico tests/security tests/channels
  tests/scheduler tests/tools tests/cli tests/memory tests/connectors
  tests/install`, `-m "not live and not cloud and not hub"`): **5895 passed,
  126 skipped, 5 deselected, 0 failed** in 855.70 s.
- `pytest tests/core`: **328 passed, 2 skipped** in 53.58 s.

Compiled but not executed: the `#[cfg(unix)]` code and its tests were built for
`x86_64-unknown-linux-gnu` with `cargo check --target ... --all-targets` and
`cargo clippy --target ... --all-targets -- -D warnings`, both exit 0, through a
temporary scaffold that was deleted afterwards. Compilation is not execution:
the 13 POSIX tests have never run.

Still **not production ready**. The P0 remains open until the `posix-shell` CI
job executes and passes; a descendant that deliberately calls
`setpgid`/`setsid` leaves the process group and is not terminated; macOS is
untested; and no second human has reviewed this change.
