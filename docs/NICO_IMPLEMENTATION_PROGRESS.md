# NICO Implementation Progress

Date: 2026-11-20
Branch: `feature/nico-complete-remediation`
Commit: `37385ad` (completion pass committed locally; **not pushed**, not installed,
not activated)

Status vocabulary is the one required by the assignment: **PASS**,
**LIVE VERIFIED**, **ACCOUNT REQUIRED**, **HARDWARE REQUIRED**, **PARTIAL**,
**FAIL**, **NOT IMPLEMENTED**.

## Phase summary

| ID | Phase | Area | Status | Evidence |
|---|---|---|---|---|
| S00 | 0 | Baseline & repository validation | **PASS** | `NICO_BASELINE_REPORT.md`; 651 passed / 3 skipped pre-work |
| S01 | 1 | Configuration, provider and model selection | **LIVE VERIFIED** | `nico/provider.py`, `nico/model_select.py`, `nico/resources.py`; live repair (`llamacpp` → Ollama), healthy status, real `qwen2.5:3b` inference, 7 + 12 tests |
| S02 | 2 | Task planning / agents | **PASS** / **LIVE VERIFIED** (decomposition) | `nico/planner.py`: validated plan JSON (ids, one target per step, known dependencies, no cycles, 12-step cap), Kahn dependency ordering, bounded retries, `${steps.<id>.output}` substitution, approval checkpoints that fail closed, cancellation, and dependents skipped when a dependency fails. Every step is dispatched through `ToolExecutor`, so the gateway/RBAC/taint checks still apply. `nico plan run` decomposes a goal with the local model or runs a plan file (`--dry-run`, `--json`) and refuses tools or agent steps it cannot run. Live: `12*12` then `+1` → `144.0` → `145.0`; 39 tests. Existing orchestrator, native_react and autonomy engine untouched |
| S03 | 3 | Memory & semantic search | **PARTIAL** → **PASS** (semantic recall) / **LIVE VERIFIED** | `nico/embeddings.py` adds real local vectors: Ollama `/api/embed` with `/api/embeddings` fallback, or CPU `all-MiniLM-L6-v2` (384-d) when the local Ollama build does not serve embeddings — which is the case on this machine (HTTP 501). `nico memory recall` now ranks semantically (`--lexical-only` opts out); live paraphrase 0.549 vs unrelated 0.275 where lexical ties both at 0.250. 31 new tests; `test_memory.py` unchanged and still passing |
| S04 | 4 | Voice experience | **PASS** / **LIVE VERIFIED** (global hotkey) | Unchanged faster-whisper/Kokoro stack (42 tests). New: `GlobalHotkeyWaiter` registers `ctrl+alt+n` with Windows `RegisterHotKey` so push-to-talk works from any window (`nico voice --push-to-talk --global-hotkey`); a chord already owned by another program is reported, never downgraded to the terminal. 12 new tests; live registration + real `WM_HOTKEY` round trip |
| S05 | 5 | Windows desktop control | **LIVE VERIFIED** (input) / **PASS** (files) | New `nico/desktop_control.py`, 12 new tools, CLI, 18 tests; live Notepad typing, `Ctrl+A/C/S`, saved-file match, cursor move/scroll, clipboard, 276 processes, 4 windows, 142 apps |
| S06 | 6 | Browser automation & transfers | **PASS** | Download gate + `browser_download`/`browser_upload`, 9 new tests, 27 with the guard suite |
| S07 | 7 | Google writes | **ACCOUNT REQUIRED** | Gmail send/draft/reply/forward/labels, Calendar create/update/delete/availability, Drive upload/move/trash/folder/rename, Tasks CRUD; 36 Google tests pass offline |
| S08 | 8 | WhatsApp | **PASS** (voice notes) / **ACCOUNT REQUIRED** (live link) | Voice-note download/transcription, 25 MB cap, durable dedupe file, 7 new tests |
| S09 | 9 | GitHub automation | **ACCOUNT REQUIRED** | Repository/branch/file/commit/PR/review/branch-delete operations, 7 new tests plus 38 existing |
| S10 | 10 | Amazon/Flipkart | **PARTIAL** (by provider limitation) | Wishlist, price history, target alerts, cart preparation that stops before checkout, 9 tests; no order tool exists because no provider exposes one |
| S11 | 11 | Home Assistant | **HARDWARE REQUIRED** (authorized instance) | Entity control plus automation list/create/delete with shell/restart refusal, 7 new tests plus 29 existing |
| S12 | 12 | Autonomy, scheduler, briefings | **PASS** (scheduler) / **PARTIAL** (voice delivery) | Hourly briefing builder, window/quiet-hours logic, cron registration, WhatsApp delivery path; 10 tests |
| S13 | 13 | Mobile PWA | **LIVE VERIFIED** (web leg) | Real server on this machine: 401 unauthenticated, dashboard with 11 health checks, `qwen2.5:3b` chat reply, persisted history; 3 tests plus the mobile suite; same backend as WhatsApp |
| S14 | 14 | Remote transport security | **PASS** (TLS) / **HARDWARE REQUIRED** (Tailscale client) | Self-signed certificate with SANs, TLS 1.2+, HTTPS server, real HTTPS `/healthz` round-trip in tests |
| S15 | 15 | Security & RBAC | **PASS** | Six roles, inheritance, allow/deny globs, integration grants, revocation, lockdown, audit, gateway enforcement; 14 tests |
| S16 | 16 | Backup, SSD, power | **PASS** (schedule/simulation) / **HARDWARE REQUIRED** (UPS, SSD) | Scheduled backups with verify/rotate, power monitoring with dry-run shutdown and SQLite checkpoint; 11 tests |
| S17 | 17 | Windows service & reliability | **LIVE VERIFIED** (recovery) / **HARDWARE REQUIRED** (cold boot, soak) | Server extra installed additively; `start/status/stop` live on `/health` 200; killed daemon restarted by `nico watchdog` in 20 s; restarts reuse the watched host/port; `watchdog start/stop/status` detached with self-registered PID; logon task runs the watchdog, not `serve`; journal-backed budget survives a watchdog restart; `install status` reports the live watchdog and its spent budget, not only the registration; 37 recovery tests |
| S18 | 18 | Dashboard & management UI | **PASS** | Dashboard endpoint returns live model/system/health/approvals/scheduler/backup/integration/security data; every exposed control maps to an existing CLI/API action |
| S19 | 19 | Installer & deployment | **PASS** (existing) / **HARDWARE REQUIRED** (clean machine) | `nico install status/apply/uninstall/update`, `nico doctor`, daemon `start/stop/status`, `nico backup` restore already implemented and tested; `install status` now includes the crash-recovery watchdog's live state; no clean-machine rehearsal |

## Phase cross-reference (D11)

The roadmap (`NICO_IMPLEMENTATION_ROADMAP.md`) numbers 16 delivery phases
`P00`–`P15`; this table numbers 20 status rows `S00`–`S19`. They measure
different things — delivery phases versus delivered surfaces — so neither is
renumbered. This table is the join between them.

| Roadmap phase | Roadmap title | Status rows here |
|---|---|---|
| P00 | Baseline audit | S00 |
| P01 | Foundation and NICO integration | S01, S02 |
| P02 | Universal permission and action gateway | S15 |
| P03 | Memory and personalisation | S03 |
| P04 | Voice and audio | S04 |
| P05 | Local AI orchestration | S01 |
| P06 | Windows desktop automation | S05 |
| P07 | Browser automation and research | S06 |
| P08 | Google productivity | S07 |
| P09 | GitHub integration | S09 |
| P10 | WhatsApp | S08 |
| P11 | Shopping and Home Assistant | S10, S11 |
| P12 | Scheduler and autonomy | S02, S12 |
| P13 | Mobile access | S13 |
| P14 | Remote access, backup, reliability | S14, S16, S17 |
| P15 | Deployment and release | S18, S19 |

Two rows have no roadmap phase of their own and are **not** new phases: **S18**
(dashboard) is a surface over the deployment/reliability work, and **S02**
(task planning/agents) is cross-cutting. The canonical capability IDs
(`NICO-C01`–`NICO-C23`) and the full mapping are in
`NICO_REQUIREMENTS_TRACEABILITY.md`.

Status words in this document mean: **PASS** = implemented and tested here;
**LIVE VERIFIED** = a real command/provider/OS run was recorded (this includes
prior sessions, where marked); **ACCOUNT/HARDWARE REQUIRED** = acceptance is
blocked on an external dependency; **PARTIAL** = a bounded surface only. None of
these words means launch-ready.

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

## Completion pass (2026-11-21)

Re-verified every finding from `NICO_FULL_AUDIT.md` against the current tree and
fixed the ones that were real and locally provable.

| Finding | Result | Evidence |
|---|---|---|
| Ruff formatting in four connector test files | **Fixed** | `ruff format --check src/ tests/` → 1576 files already formatted |
| Apple Calendar `%-d` / `%-I` on Windows | **Fixed** | portable label helpers; dedicated portability test |
| WhatsApp status only on transitions | **Fixed** | 30 s heartbeat thread with start/stop/exit lifecycle; 3 tests |
| Notification authorization not persisted | **Fixed** | append-only `notification_auth_events`, actor/reason/correlation id, verdict returned by the notifier; 5 tests |
| POSIX assumptions in security tests | **Fixed** | real Windows ACL checks; Windows process-group sandbox; POSIX skips only for privileged operations |
| CLI `KeyError: 'start_ticks'` on Windows | **Fixed** | procfs parsing normalised and guarded; 809 CLI tests pass |
| Installer `file:///C:/...` clone | **Fixed** | URI-to-local-path conversion before `git clone` |
| Audit retention had no schedule | **Fixed** | `nico/maintenance.py` called from the scheduler tick, daily and restart-safe |
| Voice session loop untested | **Fixed (injected audio)** | `tests/nico/test_voice_session.py`; a real microphone is still unverified |
| Enablement disagreement (D1) | **Fixed** | one `effective_enabled`/`profile_state` predicate feeds health and `install status` |
| Missing tool risk tiers (D5) | **Fixed** | 140 tools, 0 missing from `TOOL_RISK` |
| Rust extension (D8) | **Done (2026-11-22)** | Rust 1.89.0 + MSVC 14.44.35207 + Windows SDK 10.0.26100 built `openjarvis_rust` into `.venv` via `maturin develop`; `RUST_AVAILABLE` is `True`; `tests/memory` 236 passed / 14 skipped |
| Prune retry after a failure | **Fixed** | 300 s retry window instead of waiting a day; interrupted archive reused; 3 new tests |
| Duplicate authorization history on retry | **Fixed** | unique index ignores the attempt timestamp; 1 new test |
| Cross-process audit pruning | **Fixed** | a racing pruner now reports "already archived by another process" instead of failing on the unique anchor, and a simultaneous rename of the same archive is accepted; `tests/security/test_audit_prune_multiprocess.py` (4 tests, 10 races per run, crash and lock recovery) |
| Roadmap vs progress numbering (D11) | **Resolved (cross-reference)** | § Phase cross-reference maps `P00`–`P15` to `S00`–`S19` without renumbering history; capability IDs in `NICO_REQUIREMENTS_TRACEABILITY.md` |

Measured after this pass:

```
tests/nico                                                  1139 passed, 4 skipped
tests/channels tests/scheduler tests/tools tests/security    2835 passed, 169 skipped
tests/cli                                                    809 passed, 23 skipped
tests/memory tests/connectors tests/install                   794 passed, 116 skipped, 5 deselected

nine audited suites combined: 5577 passed, 312 skipped, 5 deselected, 0 failed
```

Measured after the native backend build (2026-11-22, same `37385ad` HEAD plus the
uncommitted completion-pass edits; Rust 1.89.0 + MSVC 14.44):

```
tests/memory                                                 236 passed, 14 skipped
tests/nico tests/security tests/channels tests/scheduler
tests/tools tests/cli tests/memory tests/connectors tests/install
                                                             5755 passed, 134 skipped, 5 deselected, 0 failed (12:39)
```

The 134 skips are 50 symlink, 49 Windows-platform installer/shell/permission,
10 optional memory backends, 10 Ollama, 4 BM25 binding gaps, and 5 other
dependency-gated cases. No skip mentions `openjarvis_rust` any more.

Measured after closing the BM25 PyO3 gap and the Windows credential-permission
test (2026-11-22, same `37385ad` HEAD plus the working-tree edits):

```
tests/memory                                                 260 passed, 9 skipped
tests/core                                                   328 passed, 2 skipped, 0 failed
tests/nico tests/security tests/channels tests/scheduler
tests/tools tests/cli tests/memory tests/connectors tests/install
                                                             5779 passed, 129 skipped, 5 deselected, 0 failed (13:49)
```

`PyBM25Memory` now exposes `delete()` and `clear()` with the core crate's
semantics, so the 4 `tests/memory/test_storage_suite.py` `[bm25]`/`[hybrid]`
skips are gone, and a stale `importorskip("rank_bm25")` no longer hides the 20
tests in `tests/memory/test_bm25.py`. The 129 remaining skips are 50 symlink, 50
Windows platform/installer/permission, 10 Ollama, 9 optional memory backends, 6
PowerShell-installer choices, and 4 real Rust `shell_exec` surface gaps (no
timeout, no env isolation, no `env_passthrough`, no output truncation).
`tests/core/test_credentials.py::test_file_permissions` now asserts the real
Windows DACL instead of POSIX mode bits, so that pre-existing failure is fixed
rather than skipped.

The completion pass is committed locally as `37385ad6e61b574ebc7346a11388f4f552d1894e`
on `feature/nico-complete-remediation`. It was **not pushed** to a remote, NICO
was **not installed** and **not activated** (`local_only = true`, no startup
entry created), and no external action was performed. "Committed locally" is
the only state change; every capability status above is unchanged.

### 2026-11-22 — shell execution parity, deterministic pruning, archive recovery

Starting HEAD for this pass was `6564af8475c4b239ded2554c599086704b579577`
(the BM25 binding + Windows DACL pass).

| Area | Change |
|---|---|
| Rust `shell_exec` | bounded timeout with process-tree termination, `env_clear` plus the Python fallback's allowlist, validated `env_passthrough`, 100 KB per-stream truncation, and a structured PyO3 reply carrying the real exit status; on Windows the command now reaches `cmd /C` verbatim (`raw_arg`) instead of being re-quoted |
| Why the four skips were real | the primary backend had none of those four behaviours and blocked inside `Command::output()`; the wrapper additionally reported `success=True` / `returncode=0` for every Rust reply, so a failing command looked successful |
| Audit pruning determinism | one pruner publishes its archive and parks on an event until the other has committed its anchor, so the losing (`IntegrityError`) path runs on every attempt; both roles are parametrised instead of relying on a timed race |
| Orphaned archive temporaries | each temporary holds an exclusive OS lease lock from before it is created until after publication; cleanup removes a temporary only after acquiring that lock (the OS releases it when a process dies) and runs at the start of every prune; unleased, locked, published, foreign and symlinked files are left alone |

Measured: `cargo test -p openjarvis-tools shell` 14 passed;
`tests/tools/test_shell_exec.py` 40 passed / 0 skipped (was 21 passed / 4 skipped);
nine audited suites **5810 passed, 126 skipped, 5 deselected, 0 failed** in 20:36;
`tests/core` 328 passed / 2 skipped; `tests/memory` 260 passed / 9 skipped;
`ruff check` and `ruff format --check` clean; `cargo clippy` exit 0;
`rustfmt --check` clean on both modified Rust files.

NICO remains uninstalled and inactive, and nothing was pushed.

## Fourth pass — independent review, POSIX status, archive browser (2026-11-22)

| Area | State |
|---|---|
| Audit retention correctness | **two defects found and fixed** (below); retention may now only remove a contiguous prefix, and a delete requires an archive that verifiably holds every row of that prefix |
| Interrupted-prune recovery | a temporary that vanishes mid-cleanup is no longer reported as a failure; the strict archive-coverage check replaces the anchor-row-only check |
| Audit archive inspection | new read-only `nico audit archives list` / `show` / `verify`, built on `mode=ro` SQLite connections; contents require the new `audit:read` capability |
| POSIX shell termination | **unverified** — WSL, containers and a POSIX host are all unavailable, and a Linux cross-check stops at `rusqlite`'s C build script; reviewed by inspection only |
| Companion test fixture | `test_an_archive_left_by_an_interrupted_prune_is_reused` now builds a faithful archive (the prefix only) instead of copying the whole live database, which previously matched the weaker check |

Defects fixed in this pass:

1. **Retention could delete a record it never archived.** Rows were selected by
   timestamp but deleted by `id <= through_id`, so a backdated event logged
   above a recent one was destroyed without an archive copy and without an
   anchor covering it.
2. **A drained audit log stopped recording a verifiable chain.** A plain
   `INTEGER PRIMARY KEY` reuses id 1 once the table is empty, putting new rows
   at or below the retention anchor: `verify_chain` skipped them (so a tampered
   record passed), and the next prune could not record its anchor at all
   (`UNIQUE constraint failed: audit_retention.archived_through_id`).

Both are covered by regression tests that fail against the previous code.

NICO remains uninstalled and inactive, and nothing was pushed.

## Fifth pass — retention diagnostics and health integration (2026-11-22)

| Area | State |
|---|---|
| Held-back records | now visible: `security/audit_retention.py` reports counts, id ranges, oldest/newest timestamps, age, whether retention is blocked and whether the condition survived a cycle, in eight distinct states |
| Owner-facing commands | `nico audit status` (read-only, `--json`, exit 1 only on an integrity failure) and `nico audit held-back` (aggregate by default, `--records` behind `audit:read`); `nico audit retention` now prints a held-back line |
| NICO health | new `audit_retention` check: `ok` when nothing is held back, `warn` for held-back records on a valid chain, `fail` for a broken chain or a missing/invalid archive, `skipped` when there is no log or retention is off |
| `jarvis doctor` | `_check_nico_audit` rewritten onto the shared diagnostic; it no longer opens the log read-write |
| Duplicate calculations | removed: `row_chain_hash()` is the single chain formula, and `retention_view()` is the single verdict |
| Automatic repair | none, deliberately: no timestamp rewrite, no id reordering, no deletion, no hash or anchor change, no archive repair, no temporary cleanup, no chain-verification bypass |

Defect fixed in this pass:

3. **`jarvis doctor` wrote to the audit log while diagnosing it.**
   `_check_nico_audit` constructed `AuditLogger(db_path=...)`, whose constructor
   runs `secure_create`, `CREATE TABLE`, schema migrations and a
   `DELETE FROM audit_retention` duplicate collapse. A diagnostic was therefore
   a writer, and a health run could change the very anchors it was reporting on.
   It now reads through `diagnose()` with `mode=ro`;
   `test_doctor_does_not_write_to_the_log` compares file digests before and
   after.

Limits of the diagnostics, stated plainly:

- "Is it getting worse" is answered per cycle, not from persisted history: the
  surfaces are stateless between runs, so `retention_view()` accepts an optional
  `previous_held_back` that nothing currently stores, and otherwise reports
  whether the oldest held-back row predates the last recorded prune. A stored
  trend would need a new state file, which this pass deliberately did not add.
- Health verifies only the newest archive's contents (existence of all of them);
  `nico audit status` and `audit archives verify` read every archive.
- Ages are computed from the database timestamps against the local clock, so a
  machine whose clock jumps backwards can produce a surprising age.

## Sixth pass — POSIX process-tree termination (2026-11-22)

The open P0 from the fifth pass was that the POSIX shell path had never been
compiled or executed. This pass closes the implementation and compilation gap
and leaves execution to Linux CI.

### The defect

`terminate_tree` (Unix branch) ran an external `kill` resolved through `PATH`.
The process-group id was already right — `run` spawns the shell with
`process_group(0)` — but the signalling program was not: with a minimal,
restricted or shadowed `PATH`, `kill` was either not found or not the system
`kill`, the group signal became no signal, and the fallback `Child::kill()`
terminated only the shell. The tool still reported a timeout, and the
descendants kept running. Nothing tested the path, because nothing on this host
could run it.

A second leak: when `try_wait` returned an error, `run` called
`child.kill(); child.wait()` — again the shell only.

### The design

- **Group creation.** `CommandExt::process_group(0)` at spawn. The shell becomes
  its own group leader, so `pgid == child pid`, and every descendant inherits
  the group unless it deliberately leaves it.
- **Group identity ownership.** The group is signalled only while the direct
  child is unreaped. An alive or zombie child holds its pid, so the kernel
  cannot have recycled the number onto an unrelated group. Signals are sent
  before the reap, never after.
- **Guarded targets.** `is_signalable_group` rejects 0, 1, this process's own
  group and this process's own pid. If the guard fails, only the child is
  killed; no group is signalled on an assumption that did not hold.
- **Graceful, then forced.** `SIGTERM` to the group, a bounded 500 ms grace,
  then `SIGKILL` to the same group. The grace is a sleep, not a poll on the
  child: polling with `try_wait` reaps, and reaping before the final signal is
  exactly what would allow group-id reuse. The price is one 500 ms grace per
  timeout, paid only when a command actually times out.
- **Bounded waits.** `reap` polls `try_wait` up to `REAP_BUDGET` (5 s) and gives
  up rather than calling `Child::wait()`, which can block forever on an
  uninterruptible process.
- **No platform dependency.** `libc` is a `cfg(unix)` dependency only; Windows
  keeps `taskkill /F /T /PID` and its existing semantics.

The change is confined to `builtin/shell.rs` plus the two manifests
(`libc` added to the workspace and, for Unix only, to `openjarvis-tools`).

### Tests

14 new Rust tests: 13 POSIX-only (`#[cfg(all(test, unix))]`) and one
cross-platform non-zero-exit test. The POSIX set covers group leadership, the
signal guard, a timed-out direct child, a sleeping descendant, a descendant that
ignores `SIGTERM`, a descendant that proves `SIGTERM` arrived first, the
just-before-deadline case, exit-vs-timeout races, repeated timeouts, four
concurrent runs, an unrelated process outside the group, a shadowed `kill` on
`PATH`, and runtime output truncation. Descendant death is proved from
`/proc/<pid>/stat` and `kill(pid, 0)`, never from the parent shell's exit.

### CI

`.github/workflows/ci.yml` gains a `posix-shell` job: pinned toolchain from
`rust-toolchain.toml` via `rustup show active-toolchain`, `build-essential` and
`pkg-config`, `cargo build -p openjarvis-tools`, the shell test filter,
`cargo clippy -p openjarvis-tools --all-targets -D warnings`, and
`rustfmt --check` on the touched file. The Python parity suite is not duplicated
there — the Ubuntu `test` matrix already runs all of `tests/`.

### Limits, stated plainly

- The POSIX tests have **never executed**. They compile for
  `x86_64-unknown-linux-gnu` (checked here through a temporary scaffold) and a
  Linux CI job exists, but the job has not run.
- A descendant that creates its own session or process group with `setsid` /
  `setpgid` escapes termination. Process groups are the mechanism, not a
  sandbox; cgroups would be a different project.
- The 500 ms grace is a fixed cost per timeout, not an adaptive wait.
- Windows termination strategy is unchanged and re-verified only on Windows.
## Multi-device audit and implementation roadmap (2026-11-22)

Scope: one owner, one central Windows laptop, and four clients (two phones, a
tablet, a second laptop). This pass **audited**; it implemented no new
subsystem. Findings and the architecture description live in
`docs/NICO_ARCHITECTURE.md` §22.

Method: read the PWA build config and API client, the FastAPI app factory,
`auth_middleware`, `ws_bridge`, the `nico/` mobile, remote, TLS, RBAC, notifier,
scheduler and backup modules, the permission gateway, the audit logger and the
scheduler store. No device, tailnet, phone or secondary machine was used, and
nothing was installed, activated or registered.

Summary of the verdicts: the **state** layer already satisfies "one backend"
(one memory DB, one queue, one approvals table, one audit chain, one backup
set). The **identity** and **process** layers do not.

| Layer | Verdict |
|---|---|
| Central memory / queue / approvals / audit | Implemented |
| Installable client UI (desktop PWA and `/m/`) | Implemented |
| Bind policy and Tailscale detection | Implemented |
| Per-device token store and revocation | Implemented, but not reachable from the app |
| Device enrollment that issues a device token | Missing (returns the shared code) |
| Credential lifetime, renewal, rotation | Missing |
| Device identity in approvals / audit / RBAC | Missing |
| TLS on the FastAPI backend | Missing (mobile server only, opt-in) |
| Client retry, reattach, idempotent chat | Missing |

---

## P0 — Security and connectivity blockers

P0-1 and P0-2 are closed (2026-11-22). Nothing should be exposed beyond
loopback until P0-3 is closed.

### P0-1 — Enrollment must issue a device token, not hand back the shared code

**Status: complete (2026-11-22).** Evidence in §23 of
`docs/NICO_ARCHITECTURE.md`, the 2026-11-22 entry in `docs/NICO_TEST_REPORT.md`,
and `TestDeviceEnrollment` in `tests/nico/test_remote.py`.

The findings below are the audit as written before the implementation; they are
kept so the gap and its fix can be read together.

- **Existing implementation:** `PairingStore` (digest, constant-time compare,
  lockout, `0600`) and `DeviceRegistry` (`nico_…` tokens, digest only, `revoke`,
  `last_seen`) both exist, and `_check_auth` already accepts a device token
  ahead of the pairing code.
- **Exact files:** `src/openjarvis/nico/mobile_web.py` (`_pair`, `_check_auth`),
  `src/openjarvis/nico/remote.py` (`DeviceRegistry.issue`),
  `src/openjarvis/cli/mobile_cmd.py` (`mobile_web`), `src/openjarvis/nico/mobile.py`
  (`_JS`, `TOKEN_KEY`).
- **Missing functionality:** `POST /v1/mobile/pair` verifies the code and
  returns `{"status": "paired", "code": <the same code>}`. It never calls
  `DeviceRegistry.issue()`, so every phone ends up holding one shared secret and
  individual revocation is not achievable in practice.
- **Tests needed:** pairing returns a token and no code; the token authenticates
  `/v1/mobile/status` and reports its device label; the code stops working for
  data routes after enrollment (or is explicitly still accepted and documented);
  revoking device A leaves device B working; a token never consumes the pairing
  lockout budget.
- **Dependencies:** none beyond the existing SQLite stores.
- **Estimated complexity:** S (one endpoint plus client storage change).
- **Acceptance criteria:** after `POST /v1/mobile/pair`, the client stores a
  `nico_…` token bound to a device id; `GET /v1/mobile/status` returns
  `device_label` from the registry; `nico remote devices list` shows one row per
  enrolled phone; revoking one row does not affect the other.

#### P0-1 implemented (2026-11-22)

All four acceptance criteria hold, and the code path was tightened further than
the audit asked for: the pairing code is **not** accepted as a data-route
credential even before enrollment, so the shared secret never authorises a
request.

- **Files changed:** `src/openjarvis/nico/mobile_web.py` (`_enroll` replaces
  `_pair`, `_check_auth` accepts only a device token, `enroll_label`,
  `enrollment_scope`, client `_JS`/HTML), `src/openjarvis/cli/mobile_cmd.py`
  (two operator-facing strings), `tests/nico/test_remote.py`,
  `tests/nico/test_mobile.py`.
- **Behaviour:** `POST /v1/mobile/pair` returns
  `{"status": "paired", "device_id", "label", "token", "created_at"}` and
  never the code. `X-NICO-Pairing` is no longer read. A server without a
  `DeviceRegistry` fails closed with `503 no-device-registry`. Approvals record
  `decided_by = mobile-web:<device-id>`.
- **Client:** token stored as `localStorage['nico.device-token']`; the legacy
  `nico.pairing` key is deleted on enrollment and on any `401`; the `?pair=` URL
  shortcut is removed; a "Disconnect this device" action forgets the token.
- **Tests:** 22 new acceptance tests in `TestDeviceEnrollment` (issuance,
  distinct tokens per device, per-device authentication, impersonation attempt,
  revocation isolation, re-enrollment, server restart, digest-only storage, list
  and error leakage, enrollment boundary, label handling, client storage, CLI
  compatibility). Focused result: 167 passed, 2 skipped (POSIX file-mode tests
  on Windows); full listed regression 5917 passed, 0 failed.
- **Incidental fix:** the served `/m/app.js` did not parse (a single-backslash
  `join('\n')` became a raw newline inside a JS string literal), which meant the
  client script could never have run. `node --check` fails on the `HEAD` version
  too, so the defect predates this work; it is fixed here and guarded by
  `test_app_script_escapes_the_newlines_it_joins`.
- **Still open under P0-2/P0-3:** no expiry or renewal for the token or the
  pairing code; no device identity in `SecurityEvent` audit rows; `/m/` is still
  a second server. See §23.6 of the architecture document.

### P0-2 — Credentials need a lifetime

**Status: complete (2026-11-22).** Evidence in §24 of
`docs/NICO_ARCHITECTURE.md`, the 2026-11-22 P0-2 entry in
`docs/NICO_TEST_REPORT.md`, and `TestDeviceTokenLifetime`,
`TestDeviceTokenRenewal`, `TestDeviceSchemaMigration`,
`TestPairingCodeLifetime` and `TestCredentialLifetimeOverHTTP` in
`tests/nico/test_remote.py`.

The findings below are the audit as written before the implementation; they are
kept so the gap and its fix can be read together.

- **Existing implementation:** `DeviceRegistry` schema has `created_at`,
  `last_seen`, `revoked_at`; `PairingStore` has `created_at`.
- **Exact files:** `src/openjarvis/nico/remote.py` (table + `verify`),
  `src/openjarvis/nico/mobile.py` (`PairingStore.pair/verify`),
  `src/openjarvis/cli/remote_cmd.py` (`devices issue`).
- **Missing functionality:** no `expires_at` and no renewal path for the API
  key, the pairing code or a device token. A stolen phone is valid forever until
  someone runs `revoke`.
- **Tests needed:** an expired token is refused with a distinct error; renewal
  extends only the presented device; expiry is compared through the injected
  clock (no sleeps); a pairing code past its TTL is refused on `/v1/mobile/pair`.
- **Dependencies:** P0-1 (a token must exist to expire).
- **Estimated complexity:** S–M (schema migration in place, plus clock tests).
- **Acceptance criteria:** `nico remote devices list` shows an expiry per device;
  a token past `expires_at` yields 401 `bad-device`; renewal is explicit and
  audited; default lifetime is documented.

#### P0-2 implemented (2026-11-22)

- **Files changed:** `src/openjarvis/nico/remote.py` (`expires_at` column plus
  in-place migration, `inspect`, `renew`, `ttl_seconds`, expiry-aware `verify`,
  `list`), `src/openjarvis/nico/mobile.py` (`PAIRING_TTL_SECONDS`,
  `MobilePairingExpiredError`, `pairing_ttl_seconds`, expiry in `pair/verify`,
  `is_expired`, `status`), `src/openjarvis/nico/mobile_web.py`
  (`POST /v1/mobile/renew`, `expired-device`/`expired-code` answers, expiry in
  status/dashboard/enrollment, client renewal + expiry handling),
  `src/openjarvis/core/config.py` (`device_token_ttl_days`,
  `mobile_pairing_ttl_minutes`), `src/openjarvis/cli/mobile_cmd.py`,
  `src/openjarvis/cli/remote_cmd.py`.
- **Defaults:** device token 30 days, pairing code 60 minutes. Both are stored
  as timestamps at issue time and both stores accept an injected clock, so no
  test sleeps.
- **Renewal:** `POST /v1/mobile/renew` rotates the presented device's digest in
  one conditional UPDATE pinned to `id AND token_hash AND revoked_at = ''`.
  Identity (`id`, `label`, `created_at`) is stable, the old token dies at commit,
  and a refused attempt leaves the working token in place. Expired or revoked
  tokens cannot renew, and a body `device_id` cannot select another device.
- **Refusal codes:** `401 expired-device` for a token past its lifetime, `401
  bad-device` for revoked/unknown, `401 expired-code` for a pairing code past
  its lifetime, `429 locked` unchanged. This is tighter than the "401
  `bad-device`" line in the acceptance criteria above, which the P0-2 brief
  superseded by requiring expired and revoked to be distinguishable.
- **Migration:** `expires_at` is added in place and is idempotent. A row that
  predates P0-2 keeps `expires_at = ''` and is treated as **expired** (fail
  closed), so those devices enroll again once. A version-1 pairing file without
  `expires_at` must be rotated with `nico mobile pair --rotate`.
- **Still open under P0-3:** no device identity in `SecurityEvent` audit rows; no
  audit row is written for renewal. A short-lived access/refresh pair remains a
  separate roadmap row.

### P0-3 — Device identity must reach approvals, audit and RBAC

- **Status: implemented 2026-11-22, uncommitted.** Mechanism in §25 of
  `docs/NICO_ARCHITECTURE.md`.
- **What was wrong:** no surface set `current_subject` (zero matches for
  `current_subject.set`) and no call site passed `subject=`, so RBAC evaluated
  the agent id or the single local owner. `SecurityEvent` had no actor or device
  field; `decided_by` was a surface label, so the audit could not say which
  phone acted.
- **Exact files:** `src/openjarvis/security/actor.py` (new: `Actor`,
  `current_actor`, `use_actor`, surface factories),
  `src/openjarvis/security/permission_gateway.py` (`_authorize` resolution,
  `approve`/`deny` attribution, `_audit_text` identity),
  `src/openjarvis/security/audit.py` (actor columns, versioned chain hash,
  archive copy), `src/openjarvis/security/audit_archives.py`,
  `src/openjarvis/security/audit_retention.py`,
  `src/openjarvis/security/types.py` (`SecurityEvent`, device event types),
  `src/openjarvis/nico/rbac.py` (`role_hint`),
  `src/openjarvis/nico/mobile_web.py` (actor scope, device audit events),
  `src/openjarvis/nico/mobile.py` (WhatsApp actor), `src/openjarvis/cli/remote_cmd.py`
  (revocation audit), `src/openjarvis/nico/maintenance.py` (audit path honours
  `OPENJARVIS_HOME`).
- **Implemented:** authenticated actor context for owner, mobile, WhatsApp and
  agent surfaces; request-scoped establishment and guaranteed reset; actor-first
  authorization with a device role hint that an explicit assignment overrides;
  fail-closed behaviour when no subject exists; actor fields in the audit chain
  with a versioned hash and an idempotent migration; approval attribution that
  makes the row and its event agree; audited enrollment, renewal and revocation.
- **Tests:** `tests/security/test_actor.py` (34) plus device-identity tests in
  `tests/nico/test_mobile.py`; counts in `docs/NICO_TEST_REPORT.md`.
- **Still open:** expiry refusals are not their own event; per-device role
  assignment is CLI-only; WhatsApp identity is the contact number; no push
  revocation and no short-lived access/refresh pair.
- **Acceptance criteria:** met — audit rows and approval rows name the requesting
  device; two devices resolve to different subjects; an unauthenticated caller
  fails closed; existing approval and RBAC tests still pass.

### P0-4 — Transport encryption on the backend, and honest URLs

- **Existing implementation:** `nico/tls.py` builds a TLS ≥ 1.2 context and
  `MobileHTTPServer` wraps its socket after `bind()`; `resolve_config_tls` reads
  `nico.tls_cert_file`/`tls_key_file`; `check_bind_safety` refuses a keyless
  non-loopback bind.
- **Exact files:** `src/openjarvis/nico/tls.py`,
  `src/openjarvis/nico/mobile_web.py` (`MobileHTTPServer.__init__`, `origin`),
  `src/openjarvis/cli/mobile_cmd.py` (printed URLs),
  `src/openjarvis/cli/serve.py` (FastAPI launch).
- **Missing functionality:** the FastAPI backend has no TLS options, so the
  React PWA relies on Tailscale's WireGuard for confidentiality or runs plain
  HTTP on a LAN. `mobile_web` prints `http://` even when it is serving HTTPS.
- **Tests needed:** printed origin matches the actual scheme with and without a
  TLS context; a TLS-configured server completes a real HTTPS round-trip (one
  exists in `tests/nico/test_tls.py`); `jarvis serve` still refuses a keyless
  non-loopback bind.
- **Dependencies:** none; `cryptography` is already an optional extra.
- **Estimated complexity:** S for the URL fix, M for backend TLS passthrough.
- **Acceptance criteria:** either the backend documents "tailnet or loopback
  only, TLS terminates at Tailscale" as a hard requirement, or it accepts
  cert/key and serves HTTPS; the CLI never prints a scheme it is not using.

### P0-5 — Make "one backend" explicit

- **Existing implementation:** `NicoMobileChat` builds its own `SystemBuilder`
  system when `ask` is not injected; `jarvis serve` builds its own; the WhatsApp
  bridge builds a third.
- **Exact files:** `src/openjarvis/nico/mobile.py` (`_ensure_system`),
  `src/openjarvis/cli/mobile_cmd.py` (`mobile_web`, `whatsapp`),
  `src/openjarvis/cli/serve.py`, `src/openjarvis/server/app.py`.
- **Missing functionality:** nothing prevents two or three processes each
  loading a model and opening the same SQLite files. State stays consistent
  (WAL + timeouts); RAM and model weight are duplicated, and an approval made in
  one process is visible to the others only because the table is shared.
- **Tests needed:** a documented single-process mode starts the mobile routes
  inside `jarvis serve`; or a test asserts the documented multi-process mode and
  its consequences.
- **Dependencies:** P0-1/P0-3 if the mobile routes are to move into FastAPI.
- **Estimated complexity:** M (mounting `/m/` on the FastAPI app) or XS (document
  the constraint and warn at startup).
- **Acceptance criteria:** either one process serves both surfaces, or startup
  prints which entry points are running and which holds the model.

---

## P1 — Required personal multi-device functionality

### P1-1 — Idempotent chat submissions

- **Existing implementation:** notification delivery already persists a
  `client_id` before transmission and dedupes on `dedupe_key`.
- **Files:** `src/openjarvis/nico/mobile_web.py` (`/v1/mobile/chat`),
  `src/openjarvis/nico/mobile.py` (`NicoMobileChat.respond`),
  `src/openjarvis/server/api_routes.py`, `src/openjarvis/scheduler/store.py`
  (pattern to copy).
- **Missing:** no client-supplied request id, so a retry after a dropped
  connection creates a second turn.
- **Tests:** same `request_id` twice returns the first reply and one history row;
  a different id creates a second turn; concurrent identical ids serialize.
- **Dependencies:** none. **Complexity:** S. **Acceptance:** replaying a POST with
  the same id is a no-op and the client can safely retry.

### P1-2 — Reattach to an in-flight turn

- **Existing implementation:** `/v1/chat/stream` streams over a WebSocket with no
  run id; `/v1/mobile/chat` is request/response.
- **Files:** `src/openjarvis/server/api_routes.py`, `src/openjarvis/server/ws_bridge.py`,
  `src/openjarvis/nico/mobile_web.py`, `frontend/src/lib/`.
- **Missing:** a turn id and a status/result endpoint, so a client that
  disconnects loses the answer.
- **Tests:** disconnect mid-turn then `GET` by id returns running or the final
  reply; the turn survives a client reconnect; the same turn is never executed
  twice.
- **Dependencies:** P1-1. **Complexity:** M. **Acceptance:** closing the app mid
  answer and reopening it shows the completed reply.

### P1-3 — One conversation history across surfaces

- **Existing implementation:** the React PWA uses the FastAPI `sessions` store;
  `/m/` and WhatsApp share `MobileConversationStore` (`nico_mobile.db`).
- **Files:** `src/openjarvis/sessions/session.py`, `src/openjarvis/nico/mobile.py`,
  `src/openjarvis/server/api_routes.py`.
- **Missing:** a conversation started on the phone `/m/` app is invisible in the
  React PWA and vice versa. Memory is shared; history is not.
- **Tests:** a turn written through one surface is listed by the other; reset
  clears only its own conversation; ids stay valid across both.
- **Dependencies:** P0-5 (one process makes this natural). **Complexity:** M.
  **Acceptance:** the owner sees one thread list regardless of device or surface.

### P1-4 — Client retry and reconnect policy

- **Existing implementation:** `apiFetch` is a thin wrapper with no retry;
  the WebSocket client has no backoff.
- **Files:** `frontend/src/lib/api.ts`, `frontend/src/lib/useAgentEvents.ts`,
  `src/openjarvis/nico/mobile_web.py` (`_JS`).
- **Missing:** bounded exponential backoff, offline detection, and a visible
  connection state on the device.
- **Tests:** a failed request retries a bounded number of times; the UI surfaces
  a disconnected state; a resumed socket does not duplicate events.
- **Dependencies:** P1-1, P1-2 for correctness of retries. **Complexity:** S–M.
  **Acceptance:** a phone that loses Wi-Fi for 30 s recovers without manual
  reload or duplicate messages.

### P1-5 — A notification path to an offline phone

- **Existing implementation:** `notifier.py` delivers through WhatsApp only, with
  deferral, backoff, `uncertain`/`approval-required` states and an idempotency key.
- **Files:** `src/openjarvis/nico/notifier.py`, `src/openjarvis/scheduler/store.py`,
  `frontend` service worker (`vite-plugin-pwa`), `src/openjarvis/nico/mobile_web.py`
  (`_SW`).
- **Missing:** Web Push (or SSE while the app is open). A phone with the app
  closed learns nothing.
- **Tests:** a deferred notification is delivered once on reconnection; a push
  failure is retryable and never marked `delivered`; the existing WhatsApp path
  is unchanged.
- **Dependencies:** VAPID keys (or reuse WhatsApp as the documented fallback).
  **Complexity:** M–L. **Acceptance:** the owner receives a scheduled-task
  notification on a phone with the PWA closed, or the docs state WhatsApp is the
  only offline channel.

### P1-6 — Device management in the app

- **Existing implementation:** `GET /v1/mobile/status` already returns
  `devices`, `device_label`, `pairing` and dashboard security state
  (`security.rbac_enforced`, `locked_down`).
- **Files:** `src/openjarvis/nico/mobile_web.py` (`_JS`, `do_GET`),
  `src/openjarvis/cli/remote_cmd.py`.
- **Missing:** no screen to see enrolled devices or revoke one from a phone; it
  is CLI-only today.
- **Tests:** the status payload lists active devices; revoke from the app
  requires the owner role and refuses for a revoked device.
- **Dependencies:** P0-1, P0-3. **Complexity:** S–M. **Acceptance:** the owner can
  see and revoke a lost phone from another phone.

---

## P2 — Convenience and interface improvements

| Item | Existing | Files | Missing | Tests | Deps | Complexity | Acceptance |
|---|---|---|---|---|---|---|---|
| Retire or clearly label `/m/` as a fallback | Two installable UIs exist | `frontend/`, `nico/mobile_web.py` | A single recommended client; the React PWA already has full parity | Both build and load | — | S | Docs name one primary client; the other is marked fallback |
| Tablet / large-screen layout | React PWA is responsive by default | `frontend/src/pages`, `styles` | A deliberate two-pane layout at tablet widths | Visual check only | — | S–M | Usable at 1024×768 without horizontal scroll |
| Server URL + key entry on mobile | `getBase()` reads saved `apiUrl`/`apiKey` | `frontend/src/lib/api.ts`, `SettingsPage.tsx` | A mobile-first settings screen for a tailnet URL | Saved URL is used by the next request | — | XS | A phone can be pointed at the laptop from the UI |
| Device list with `last_seen` in the UI | `/v1/mobile/status` exposes counts | `nico/mobile_web.py`, `nico/remote.py` | A rendered list per device | Payload test | P0-1 | S | Each device shows label + last seen |
| Offline app shell | workbox globs + `/m/sw.js` exist | `frontend/vite.config.ts`, `nico/mobile_web.py` | Offline queue for queued messages | Reload while offline shows the shell | P1-4 | S | App opens with no network and states it is offline |

## P3 — Optional enhancements

| Item | Existing | Files | Missing | Tests | Deps | Complexity | Acceptance |
|---|---|---|---|---|---|---|---|
| QR-code enrollment | 12-char code typed by hand | `nico/mobile.py`, `frontend` | A QR encoding a one-time enrollment URL | Token issued once, code expires | P0-2 | S | Scanning enrolls a device without typing |
| Per-device client certificates (mTLS) | TLS server context exists | `nico/tls.py` | Client CA and per-device certs | Handshake accepted/refused per device | P0-2 | M | Revocation is a CA operation |
| Short-lived tokens with refresh | Digest-only long-lived tokens | `nico/remote.py` | Access/refresh pair | Expiry + refresh round-trip | P0-2 | M | A stolen access token expires in minutes |
| Multi-user tenancy | Single-owner RBAC | `nico/rbac.py` | Subject isolation, per-user memory | Two-user isolation | — | L | Explicitly out of scope unless the owner asks |
| Battery-aware scheduling on the laptop | `nico/power.py` UPS monitoring | `nico/power.py`, `nico/scheduler.py` | Defer heavy tasks while on battery | Deferral decision test | — | M | Heavy jobs wait for AC power |
