# NICO Phase 1 — Implementation Report

Scope: D1 configuration/health consistency, D5 risk and capability
classification, D6 security profiles and RBAC, executor bypass audit, approval
and audit hardening, `doctor`, supervised log rotation.
Baseline: `docs/nico/PHASE1_BASELINE.md` (HEAD `f33cbbc`, 904 NICO tests passing).

Verdict: **COMPLETE**, with the test-only and account/hardware-dependent items
listed in §F. No item in Phase 1 scope is left unimplemented.

`PHASE1_BASELINE.md` is authoritative and was not edited by this work: its 128
risk tiers, 39 empty `ToolSpec` capability lists and `system:admin` channel
listings are the historical measurements. Post-change measurements appear in
sections B and E below, separately.

---

## A. Baseline

Measured before changing anything on branch `feature/nico-complete-remediation`
at `f33cbbc` with a clean tree:

```text
./.venv/Scripts/python.exe -m pytest tests/nico
904 passed, 4 skipped in 75.25s
```

140 tools registered; 12 without an explicit risk tier; 39 whose `ToolSpec`
declares no capability; 23 `ToolExecutor` sites; 8 executor calls; 2 tool bodies
invoked directly; no retention, prune or audit CLI; no rotation for supervised
logs; `doctor` had no NICO checks. Details and the D1 reproduction are in the
baseline document.

## B. What was implemented

### D1 — one source of truth for configuration state

* New `src/openjarvis/nico/status.py`: `ConfigFacts` (file exists? parses?
  `[nico]` section present? `enabled` set/true/false? invalid settings?),
  `Requirement`, `NicoStatus` and `evaluate_status()`, which yield the states
  `not-configured`, `disabled`, `ready`, `installed`, `running`, `degraded`,
  `failed`.
* Fact gathering is side-effect free: it reads the TOML file and validates it
  without activating an identity, so `install status` and `health` describe the
  same object.
* `disabled` is keyed to the *file*, not to the process. A process running under
  the `nico` command identity with `[nico] enabled` unset is reported as
  `disabled` plus a warning ("this process runs under the `nico` identity, but
  `[nico] enabled` is not set"), instead of being silently reported as healthy.
* `installer.py` loses its ad-hoc TOML check and `ready` is derived from the
  status model; `InstallPaths.config_path` now honours `OPENJARVIS_CONFIG`.
* `health.py` shares the same facts and adds a `config` check plus
  `HealthReport.state` / `HealthReport.config`.

Live evidence on this machine, with the real user configuration:

```text
$ openjarvis nico install status
state: disabled
config: C:\Users\yatin\.openjarvis\config.toml — [nico] enabled is not set

$ openjarvis nico health            # plain process
config: ok — C:\Users\yatin\.openjarvis\config.toml
state: disabled

$ openjarvis nico health            # as the `nico` identity
warning: This process runs under the `nico` command identity, but
         [nico] enabled is not set. Set enabled = true for the server,
         scheduler and watchdog to load NICO too.
```

Both commands now agree that the file exists, parses, and does not enable NICO.

### D5 — risk classification

* `permission_gateway.TOOL_RISK` gained the 12 missing entries, so **140/140**
  registered tools have an explicit tier. Verified by
  `tests/security/test_tool_inventory.py` and by `jarvis doctor`
  ("Tool risk coverage — 140/140 tools classified").
* Unknown tools still fail closed at MEDIUM (or higher when the command or path
  is destructive, unchanged from before).
* `channel_list` and `channel_status` are read-only listings and no longer
  demand `system:admin`; their canonical capabilities are now empty and their
  risk stays READ_ONLY.
* Two more tools required `system:admin` without performing any administrative
  operation, so ordinary roles could never call them. Both now require only
  what they use: `record_decision` → `memory:write`; `execute_pending_actions`
  → `memory:read`, `memory:write`, `channel:send`, `network:fetch`. This is the
  minimum for the work they do, not a blanket grant.

### D5b — capability classification and the two representations

The baseline is explicit and is **not** rewritten: all 140 tools had a
canonical `DEFAULT_TOOL_CAPABILITIES` entry (none was missing), while **39**
`ToolSpec.required_capabilities` lists were empty. The earlier assumption that
those 39 were "missing canonical declarations" was wrong. The actual defect was
two representations of the same fact that had drifted:

* `DEFAULT_TOOL_CAPABILITIES` is the reviewed declaration of record and is the
  enforced floor (`canonical_tool_capabilities()`).
* `ToolSpec.required_capabilities` is what the gateway receives as the
  request's capabilities; an empty list therefore under-described the tool even
  though execution was still gated by the floor.

Resolution — one source, no duplicated lists:

* `ToolSpec.__post_init__` fills an omitted `required_capabilities` list from
  `DEFAULT_TOOL_CAPABILITIES` for the same tool name. The 39 empty specs now
  resolve to the reviewed set automatically; nothing has to be re-listed in 25
  modules, so the representations cannot drift again.
* A tool that is not inventoried keeps an empty spec and still fails closed:
  `canonical_tool_capabilities()` returns `system:admin` at execution time.
* Two specs were found *under*-declaring against the registry and were
  corrected explicitly: `audio_transcribe` now declares `network:fetch` as well
  as `file:read` (it uploads audio to a transcription API) and `image_generate`
  declares `file:write` as well as `network:fetch` (it writes the image).
* Post-change measurement: **140/140** tools have a non-empty spec wherever the
  canonical set is non-empty, **0** mismatches between the two representations,
  and **0** tools with an empty spec but a non-empty canonical declaration.
  `tests/security/test_tool_inventory.py` asserts exact set equality for every
  tool, so either representation cannot silently weaken the other.
* New `src/openjarvis/tools/inventory.py` reports the union of the live
  `ToolRegistry` and the built-in tool classes. It never reloads a module:
  re-executing a tool module replaces its class objects and breaks every caller
  that imported the old ones (this was observed as a test-order failure while
  developing the doctor check, so the reload approach was removed).
* Coverage checks therefore cannot pass vacuously on an empty registry, and a
  tool that is registered at runtime is still covered.

### D6 — security profiles and RBAC

* `core/config.py` adds `development`, `supervised` and `restricted` presets
  next to the existing `personal`, `shared`, `server`; `known_security_profiles()`
  and `RBAC_PROFILES`/`GATEWAY_REQUIRED_PROFILES` expose them.
* Profiles never set `nico.enabled`: adopting a security posture does not turn
  NICO on behind the user's back.
* `rbac_enforced()` derives enforcement from the profile (or an explicit
  `rbac_enforce`), and `rbac_from_config` uses it, so the profile actually
  enforces RBAC rather than merely naming it.
* `nico/profile.py` validates that `supervised` and `restricted` have a gateway
  and a non-empty `audit_log_path`; violating that is a hard configuration
  error, not a warning.
* **Latent bug fixed:** the gateway called the `current_subject` ContextVar as a
  function, so every remote subject failed RBAC. It now uses
  `current_subject.get()`; remote subjects are bound to their role and a
  read-only role cannot escalate by calling a high-risk tool.
* New configuration fields `security.fail_closed` and
  `security.audit_retention_days` (with `nico.` overrides).

### Executor bypasses

* New `src/openjarvis/security/internal_dispatch.py` dispatches an internal
  `ToolCall` through `ToolExecutor`, i.e. through the permission gateway and the
  audit log, without constructing an executor ad hoc.
* `nico/briefing.py` (digest collection) and `agents/hybrid/_base.py` (Tavily
  search) now use it; these were the only two tool bodies invoked directly.
* `tools/_stubs.py` audits the *outcome* of every executor call (`tool-result-success`
  / `tool-result-failure`), so an exception no longer leaves only an "allowed"
  row behind.
* Remaining `.execute()` occurrences were audited and are not bypasses:
  `agents/tool_resolver.py` is a sanctioned wrapper, `tools/*.py` call the Rust
  acceleration *inside* their own gated body, `channels/gmail.py` executes
  Google HTTP requests, `security/audit.py` executes SQL, `agents/rlm.py` runs
  sandboxed REPL code, `cli/skill_cmd.py` executes skills.

### Approval and audit hardening

* Approval previews, persisted requests and audit previews now redact
  credential-bearing argument names (`password`, `secret`, `token`,
  `api_key`, `authorization`, `credential`, `private_key`, nested
  dictionaries/lists included), on top of the existing token-pattern stripping.
* `audit_retention` table, `AuditLogger.prune()` (archive-then-delete, verify
  the chain first, keep a retention anchor), and `retention_anchor()` /
  `retention_history()`.
* New `openjarvis audit verify|retention|prune` CLI (`cli/audit_cmd.py`).

Live evidence on the real audit database (no rows were deleted):

```text
$ openjarvis audit verify
audit chain valid — 14 row(s) in C:\Users\yatin\.openjarvis\audit.db
$ openjarvis audit retention
audit log: C:\Users\yatin\.openjarvis\audit.db
policy: keep everything (retention disabled)
rows: 14
```

### Doctor

`jarvis doctor` now reports, and tests cover: NICO configuration facts and
state, tool risk coverage, tool capability coverage, approval gateway presence
and profile consistency, audit-log validity and retention, installation state
(without installing anything) and log rotation. Real output of this machine:

```text
! NICO configuration   enabled is not set (the profile is disabled)
✓ Tool risk coverage   140/140 tools classified
✓ Tool capability coverage 140/140 tools declare capabilities
! Approval gateway     Not installed in this process (NICO profile is off)
✓ Audit log            14 event(s), chain valid
! NICO installation    NICO is disabled in …config.toml
✓ Log rotation         Configured (rotate at 5 MiB)
15 passed, 19 warnings, 0 failures
```

### Supervised logging

* `serve --log-file/--log-max-bytes/--log-backups` installs a
  `RotatingFileHandler` (new `cli/log_config.py`) on the root logger *and* on
  the uvicorn loggers (`log_config=None` so uvicorn does not replace it).
* `daemon_cmd start` passes `--log-file` and redirects the child's stdout/stderr
  to `server.console.log` (`InstallPaths.console_log_path`).
* The generated wrapper rotates that capture itself (5 MiB × 3 by default) with
  batch/sh logic, and `nico/recovery.py` reports the size.

## C. Files

New:

```text
src/openjarvis/nico/status.py                 shared config facts and states
src/openjarvis/nico/log_rotation.py           rotation helpers
src/openjarvis/security/internal_dispatch.py  gated internal tool dispatch
src/openjarvis/tools/inventory.py             registry-independent tool inventory
src/openjarvis/cli/audit_cmd.py               audit verify/retention/prune
tests/nico/test_status.py                     (53 incl. inventory tests)
tests/nico/test_security_profiles.py
tests/nico/test_log_rotation.py
tests/nico/test_executor_paths.py
tests/nico/test_doctor_nico.py
tests/security/test_tool_inventory.py
tests/security/test_audit_retention.py
tests/security/test_execution_audit.py
```

Modified:

```text
src/openjarvis/cli/{__init__,daemon_cmd,doctor_cmd,log_config,serve}.py
src/openjarvis/core/config.py
src/openjarvis/nico/{briefing,health,installer,profile,rbac,recovery}.py
src/openjarvis/security/{audit,capabilities,permission_gateway}.py
src/openjarvis/tools/{audio_tool,image_tool}.py
src/openjarvis/server/daemon.py
src/openjarvis/tools/{__init__,_stubs}.py
src/openjarvis/agents/hybrid/_base.py
tests/nico/{test_briefing,test_health_cli,test_installer}.py
tests/security/test_capabilities.py
```

## D. Verification actually executed

| Command | Result |
| --- | --- |
| `pytest tests/nico -q` (after) | **981 passed, 4 skipped in 95.55s** (baseline 904/4) |
| `pytest tests/security -q` (after) | **734 passed, 12 failed, 138 skipped in 28.53s** |
| `ruff check src/openjarvis tests/nico tests/security` | All checks passed |
| `ruff format --check src/openjarvis tests/nico tests/security` | 847 files already formatted |
| `jarvis doctor` | 15 passed, 0 failures (NICO section above) |
| `nico install status` / `nico health` | agree: file exists, parses, `disabled` |
| `audit verify` / `audit retention` | chain valid, 14 rows, retention disabled |
| Collected new tests | 77 new NICO tests + 43 new security tests |

The 12 `tests/security` failures are pre-existing environment failures, not
regressions:

* `tests/security/test_file_permissions.py` (5) assert POSIX modes
  (`assert 438 == 384`, i.e. Windows reports `0o666` for a `0o600` request).
* `tests/security/test_subprocess_sandbox.py` (7) need `os.setsid`
  (`AttributeError: module 'os' has no attribute 'setsid'`).

Neither file, nor the modules they exercise, is touched by this work. They were
already failing before Phase 1 for the same reason.

## E. Security audit after the change

| Question | Answer |
| --- | --- |
| Tools registered | 140 |
| Tools with explicit risk tier | **140 / 140** (was 128) |
| Tools with capability declaration of record | **140 / 140** |
| Tools with `ToolSpec` capabilities empty (canonical non-empty) | **0** (baseline: 39) |
| `ToolSpec` vs canonical set equality | **140 / 140** (tested for every tool) |
| `ToolExecutor` construction sites | 23 |
| `.execute(ToolCall)` calls through executors | 8 (+ new internal dispatch helper) |
| Direct tool-body calls bypassing the gateway | **0** (was 2) |
| Consequential paths with no approval for HIGH/CRITICAL | 0 |
| Approval bound to tool + arguments + agent | Yes (`arguments_digest`, covered by existing tests) |
| Expired / replayed / declined approvals usable | No (tests: `test_expired_approval_cannot_be_approved`, `test_approval_authorizes_exactly_one_matching_call`, `test_denied_approval_never_authorizes`) |
| Execution outcome audited (success and failure) | Yes, new (`test_failed_execution_is_audited`) |
| Credentials in arguments logged | No — redacted in preview, store and audit (`test_sensitive_arguments_*`) |
| Audit chain tamper evidence | `audit verify` + `prune()` verifies before deleting |
| Unknown tools | fail closed at MEDIUM, `tool:invoke` floor |

Residual risks, stated rather than hidden:

1. Remote MCP tool names are dynamic, so they cannot be pre-classified; they
   fall back to MEDIUM and require approval like any unknown tool.
2. `ToolSpec` capabilities are derived from the canonical table rather than
   written out per module. That removes the drift that produced the 39 empty
   specs, but it also means a reviewer reads the reviewed set in one place
   (`security/capabilities.py`) instead of next to each tool.
3. RBAC depends on interfaces setting `current_subject`; mobile and WhatsApp
   set it, but a new channel that forgets to will fail closed rather than run
   unrestricted (verified by the fail-closed tests).

## F. Remaining issues and limits of this verification

Implemented but **not live-verified** in this pass (deliberately, to keep the
machine untouched and because Phase 1 forbids installing anything):

* Rotation inside a real long-running supervised `serve` was tested through the
  handler and the generated wrapper, not through a multi-day process.
* `audit prune` was exercised against temporary databases only; it was **not**
  run against the user's 14-row audit log, so no real audit rows were removed.
* RBAC profiles were verified through the gateway and its tests, not through a
  signed-in WhatsApp or mobile session.
* Startup installation, systemd/Task Scheduler units and the watchdog were not
  installed (explicitly out of scope).

Unchanged external requirements: Google/GitHub OAuth credentials, a WhatsApp
phone number, Home Assistant and Tailscale access, and a UPS for cold-boot
continuity remain **ACCOUNT/HARDWARE REQUIRED** and block nothing in Phase 1.

Known out-of-scope test state: the wider non-NICO suite still reports failures
unrelated to this work (missing `openjarvis_rust` in some environments,
POSIX-only assertions on Windows, stale expectations). The NICO, security and
inventory suites listed above are the ones this change is measured by.

## G. Final decision

**COMPLETE.** Every Phase 1 task has a mechanism in the code, and every
mechanism is proven by executed tests or by the commands shown above; no
security control was weakened, no test was skipped or deleted, no mocked
production path was added. The items that remain are either explicitly out of
scope (installation, startup tasks) or listed in §F as verification limits to be
exercised when a supervised deployment is actually installed.
