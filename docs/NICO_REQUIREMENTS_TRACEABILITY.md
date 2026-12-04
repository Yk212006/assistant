# NICO Requirements Traceability

Date: 2026-11-21
Branch: `feature/nico-complete-remediation` (HEAD `37385ad`, committed locally, not pushed)
State 2026-11-22: the native `openjarvis_rust` extension was built into `.venv`,
its `BM25Memory.delete()`/`clear()` bindings were added, the
`test_credentials.py` Windows DACL assertion replaced the POSIX-mode assertion,
and then the Rust `shell_exec` gaps were closed (timeout, environment isolation,
`env_passthrough`, output truncation), audit pruning gained forced-order
cross-process tests, and orphaned archive temporaries gained lease-based cleanup.
Measured: `tests/memory` 260 passed / 9 skipped, `tests/core` 328 passed / 2
skipped / 0 failed, nine suites 5810 passed / 126 skipped, `cargo test -p
openjarvis-tools shell` 14 passed. No push; NICO not installed and not activated.

## Purpose

The completion report repeated the audit's figure of **259 original
requirements** and separately the **23 major capability areas**. Those are two
different measurement systems and must not be averaged. This document records
what could actually be recovered from the repository, maps it to the 23 areas,
and states plainly what could not be recovered rather than inventing entries.

## What was searched

| Source | Result |
|---|---|
| `docs/` (all NICO reports, roadmap, matrix, baseline, phase reports) | 16 roadmap phases, 20 progress rows, 123 capability-evidence rows, 31 remediation-addendum rows |
| `docs/nico/PHASE1_BASELINE.md`, `PHASE1_PROGRESS.md`, `PHASE1_IMPLEMENTATION_REPORT.md` | Requirement-style tables for the Phase 1 slice only |
| Git history (`git log --all -S"259" -- docs`, `-S"requirement inventory"`) | No commit introduces a 259-item list |
| Repository-wide grep for `259`, `REQ-`, `requirement inventory` | No matching document |
| `tests/` | Acceptance behaviour, not a numbered requirement source |
| GitHub issues / prior conversations | Not present in this checkout |

**Conclusion:** the 259-item inventory is not recoverable from this repository or
its available history. It was produced outside the tree. No 259 rows are
fabricated here. The traceable requirement surface is the 23 capability areas,
each backed by named tests and commands.

## Canonical identifiers

| Scheme | Meaning | Count |
|---|---|---|
| `NICO-C01` … `NICO-C23` | Capability area (the audited grouping) | 23 |
| `NICO-P00` … `NICO-P15` | Roadmap phase (`NICO_IMPLEMENTATION_ROADMAP.md`) | 16 |
| `NICO-S00` … `NICO-S19` | Progress status row (`NICO_IMPLEMENTATION_PROGRESS.md`) | 20 |
| `EV-*` | Evidence rows in `NICO_FEATURE_MATRIX.md` ("Verified NICO capabilities" and the remediation addendum) | 123 + 31 |

The roadmap and the progress table use different phase splits. They are not
renumbered — historical records keep their original numbers — and are joined by
the cross-reference in `NICO_IMPLEMENTATION_PROGRESS.md` (§ *Phase
cross-reference*). The 23 capability areas are the only canonical requirement
inventory used for progress percentages.

## Capability → phase → evidence map

| ID | Capability area | Roadmap phase | Progress row | Matrix evidence | Status |
|---|---|---|---|---|---|
| NICO-C01 | Identity, config, local-only enforcement | P01 | S01 | *Verified NICO capabilities* (identity/config/llamacpp rows) | TESTED |
| NICO-C02 | Permission gateway and approvals | P02 | S15 | gateway and bypass rows | TESTED |
| NICO-C03 | RBAC roles and enforcement | P02 | S15 | RBAC rows | TESTED |
| NICO-C04 | Audit chain and retention | P02 | S15 | audit rows + retention tests | ACCEPTED (local) |
| NICO-C05 | Memory (short/long/semantic/backup) | P03 | S03 | memory rows | TESTED (native backend built 2026-11-22; BM25 `delete()`/`clear()` exposed and tested the same day) |
| NICO-C06 | Voice (wake word, PTT, TTS, barge-in) | P04 | S04 | voice rows | TESTED; live mic UNVERIFIED |
| NICO-C07 | Local model lifecycle and Ollama | P05 | S01 | model rows | INTEGRATION VERIFIED (prior) |
| NICO-C08 | Windows desktop automation | P06 | S05 | desktop rows | TESTED; live prior |
| NICO-C09 | Browser automation and injection defence | P07 | S06 | browser/research rows | TESTED |
| NICO-C10 | Google Workspace | P08 | S07 | Google rows | TESTED offline; ACCOUNT REQUIRED |
| NICO-C11 | GitHub | P09 | S09 | GitHub rows | TESTED offline; ACCOUNT REQUIRED |
| NICO-C12 | WhatsApp dual account and delivery | P10 | S08 | WhatsApp rows | TESTED offline; ACCOUNT REQUIRED |
| NICO-C13 | Shopping assistance | P11 | S10 | shopping rows | TESTED offline; ACCOUNT REQUIRED |
| NICO-C14 | Home Assistant | P11 | S11 | Home Assistant rows | TESTED offline; HARDWARE REQUIRED |
| NICO-C15 | Scheduler and autonomy | P12 | S12 | scheduler/autonomy rows | TESTED; live prior |
| NICO-C16 | Notifications and briefings | P12 | S12 | notification/briefing rows | TESTED; delivery live UNVERIFIED |
| NICO-C17 | Mobile PWA (shared backend) | P13 | S13 | mobile rows | TESTED; phone UNVERIFIED |
| NICO-C18 | Remote access and Tailscale | P14 | S14 | remote/TLS rows | TESTED; tailnet BLOCKED |
| NICO-C19 | Backup and encrypted SSD | P14 | S16 | backup rows | TESTED; SSD HARDWARE REQUIRED |
| NICO-C20 | Power / UPS handling | P14 | S16 | power rows | TESTED (dry-run); UPS HARDWARE REQUIRED |
| NICO-C21 | Installer, supervisor, startup | P15 | S17, S19 | installer/recovery rows | TESTED; activation BLOCKED (owner) |
| NICO-C22 | Dashboard / management surface | *(no dedicated phase)* | S18 | dashboard rows | TESTED (thin coverage) |
| NICO-C23 | Agents, planning, cross-component flows | P01, P12 | S02 | planner/orchestrator rows | TESTED; live prior |

Two documentation gaps are visible in the map and are preserved rather than
papered over:

- **C22 (dashboard)** has a progress row but no roadmap phase. It is a surface
  over S17/S19 rather than a separate delivery phase.
- **C23 (planning/agents)** appears under roadmap P01 and P12 and has its own
  progress row (S02) with no roadmap phase of its own.

## Unreconciled scope

These items appear in earlier NICO scope discussions and reports but cannot be
matched to a recoverable original requirement. Their disposition is unchanged
from the existing documentation:

| Item | Disposition |
|---|---|
| Native iOS / Android applications | Out of scope by design; requirement is PWA + WhatsApp |
| Marketplace checkout / order placement | Not implemented; no provider exposes a compliant checkout API; cart plan stops at review |
| Telephony / SMS fallback | Not implemented; no compliant provider selected or authorized |
| Cloud model providers | Existing and off by default (`local_only = true`); untested here by design |
| Voice barge-in against a real speaker | Implemented; hardware acceptance not performed |
| Multi-hour soak and cold-boot recovery | Implemented recovery paths; hardware/time acceptance not performed |

If the original 259-item list becomes available, add rows to the table above
citing its source; do not renumber the capability IDs.

## Progress measurement rule

Progress is reported against `NICO-C01`…`NICO-C23` only:

- Implementation: a capability has code in the tree.
- Automated verification: named tests for it pass in the nine audited suites.
- Live integration acceptance: a real provider/hardware/account run is recorded.
- Launch readiness: none of the above alone; it also requires the owner actions
  in `NICO_FINAL_ACCEPTANCE_REPORT.md`.

Feature-matrix evidence rows are supporting detail, not additional
requirements, and are never counted as a second requirement surface.

## Fourth pass (2026-11-22)

Independent review of audit pruning and archive recovery found and fixed two
retention defects (a record could be deleted without being archived; a drained
log could not record a verifiable chain) and one low-severity reporting defect,
and added a read-only archive inspector with a separate `audit:read` permission
for record contents. POSIX shell termination remains **unverified**: this host
has no WSL, container runtime or POSIX environment, and a Linux cross-check is
blocked by `rusqlite`'s C build script. No claim of production readiness is
made or implied.

## Fifth pass (2026-11-22)

No capability ID was added, renumbered or widened. This pass makes the existing
audit-retention evidence observable:

- `security/audit_retention.py` is the single read-only diagnostic
  (`diagnose()` for the facts, `retention_view()` for the verdict), and
  `row_chain_hash()` is the single chain formula shared with logging and archive
  verification.
- `nico audit status` / `nico audit held-back` expose that diagnostic to the
  owner; record contents still require `audit:read` through the existing
  `CapabilityPolicy`.
- `nico health` and `jarvis doctor` report the same verdict: `warn` for held-back
  records on a valid chain, `fail` for a broken chain or missing/invalid
  archive, `skipped` when there is no log or retention is disabled.
- A defect was found and fixed: `jarvis doctor` opened the audit log read-write
  (`AuditLogger`) while diagnosing it, so a diagnostic could create tables and
  collapse duplicate anchors. It now reads with `mode=ro`.

POSIX shell termination remains **unverified** on this host, and no claim of
production readiness is made or implied by this pass.

## Sixth pass — P0 POSIX shell execution (2026-11-22)

This pass addresses the P0 that every previous pass left open: the POSIX shell
path had not been compiled or executed.

Requirement → evidence:

- **A timed-out command must not leave descendants running.** `run` spawns the
  shell with `process_group(0)`; `terminate_tree` signals that group with
  `SIGTERM`, waits a bounded 500 ms, then `SIGKILL`s it. Evidence:
  `a_timed_out_tree_terminates_a_sleeping_descendant`,
  `repeated_timeouts_leave_no_orphans`,
  `a_descendant_that_ignores_sigterm_is_force_killed`.
- **Termination must not depend on `PATH`.** The group signal is `kill(2)` via
  `libc`, not an external program. Evidence:
  `a_shadowed_kill_on_path_does_not_weaken_termination` (fake `kill` first on
  `PATH`, never executed, descendant still dies). This is the regression test
  for the defect this pass found.
- **Graceful first, forced after a bounded grace.** `SIGTERM`, `TERM_GRACE`,
  `SIGKILL`. Evidence: `a_timed_out_tree_receives_sigterm_before_sigkill`
  (marker written by the descendant's trap),
  `a_descendant_that_ignores_sigterm_is_force_killed` (elapsed time shows the
  grace was not skipped).
- **Never signal the parent or unrelated processes.** `is_signalable_group`
  refuses 0, 1, own group and own pid; the group is signalled only while the
  child is unreaped, so its id cannot have been recycled. Evidence:
  `this_process_and_its_group_are_never_signal_targets`,
  `an_unrelated_process_is_not_signalled`.
- **Reap the child; no zombies; no unbounded waits.** Bounded `reap` replaces
  `Child::wait()` on the timeout path. Evidence:
  `a_spawned_shell_leads_its_own_process_group` (child reaped).
- **Preserve Windows behaviour.** `taskkill /F /T /PID` is unchanged; 15 Rust
  shell tests and 41 Python `shell_exec` tests pass on Windows.
- **Compile and execute on Linux.** Compiled for `x86_64-unknown-linux-gnu` with
  `cargo check --all-targets` and clippy `-D warnings` (exit 0, test target
  included); **execution is pending**. CI job `posix-shell` in
  `.github/workflows/ci.yml` builds the crate, runs
  `cargo test -p openjarvis-tools --lib -- builtin::shell`, clippy and a
  `rustfmt --check` on the touched file.

P0 status: **not closed.** Implementation, tests and CI exist; the Linux tests
have not run, so no claim about POSIX runtime behaviour is made. A descendant
that calls `setpgid`/`setsid` leaves the group and is not terminated, and macOS
is untested.
