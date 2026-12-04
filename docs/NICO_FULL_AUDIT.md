# NICO Full Audit

Date: 2026-11-20
Branch: `feature/nico-complete-remediation` at `03131f2` (three commits ahead of
`origin`, nothing pushed)
Host: Windows 11 laptop, 16 GB RAM, CPU inference, `.venv` Python 3.11.9
Method: measured on this machine, not copied from earlier reports — file and
line counts, registry contents, module coverage, live commands, audit database
and security call sites were all re-read for this audit. Where a claim could not
be measured, it is marked as unproven rather than assumed.

## Verdict

> **Status update (2026-11-21).** Re-checked against the current tree. D1 is
> fixed by a single `effective_enabled`/`profile_state` predicate shared by
> health and `install status`; D5's risk-tier half is fixed (140 registered
> tools, 0 missing from `TOOL_RISK`); D9 log rotation is wired into the
> supervised wrapper and `serve --log-file`; D10 retention now also runs on a
> schedule (`nico/maintenance.py` from the scheduler tick, still opt-in via
> `security.audit_retention_days`, default 0); D3's loop now has an
> injected-audio integration test (a real microphone is still unverified); D7's
> Windows failure classes are fixed for the nine audited suites (0 failed — see
> `NICO_TEST_REPORT.md`). D2 remains a deliberate not-installed dev checkout, D8
> remains blocked by the absent Rust toolchain, and D11 (roadmap vs progress
> numbering) is resolved by a cross-reference table that keeps both historical
> numbering schemes intact (`NICO_IMPLEMENTATION_PROGRESS.md` § Phase
> cross-reference, `NICO_REQUIREMENTS_TRACEABILITY.md`).

The code is real and large, and the NICO layer is genuinely exercised: 904
passing NICO tests at 80 % statement coverage, and several capabilities proven
live on this machine (local inference, embeddings, global hotkey, desktop
control, crash recovery, PWA backend, task planning).

Two things are *not* true of this checkout right now and both are worth saying
plainly:

1. **This installation is not "installed".** `nico install status` reports
   `ready: no` — no `[nico]` section in `config.toml`, no `nico` shim, no logon
   task, no Startup entry, and the crash-recovery watchdog is not running. The
   code for all of it exists and is tested; this host is running from a source
   checkout with a hand-made config.
2. **The rest of the repository does not pass on Windows.** The full
   non-NICO suite is **121 failed, 9,798 passed, 306 skipped** on this host
   (CI's marker filter, `-n 6`): an unbuilt Rust extension, POSIX assumptions
   and a few stale expectations. None of the failures is in code this branch
   touched, and the same `openjarvis_rust` failures were already recorded at
   baseline — but "the project's test suite is green" is only a true statement
   for the NICO subset here.

## 1. What is in the repository

| Area | Files | Lines | Contents |
|---|---:|---:|---|
| `src/openjarvis/nico/` | 37 | 18,095 | The NICO layer: identity, profile, memory, embeddings, voice, planner, desktop, provider, RBAC, backup, power, recovery, mobile, TLS, dashboard, briefings, price watch, models, health, installer |
| `src/openjarvis/tools/` | 64 | 19,332 | 140 registered tools |
| `src/openjarvis/cli/` | 76 | 22,519 | 66 top-level commands (OpenJarvis + NICO) |
| `src/openjarvis/agents/` | 54 | 24,364 | 22 registered agents |
| `src/openjarvis/connectors/` | 44 | 16,155 | Google, GitHub, WhatsApp, Home Assistant, OAuth, messaging channels |
| `src/openjarvis/security/` | 23 | 6,809 | Permission gateway, capabilities, RBAC, SSRF/injection guards, audit, file policy, sandbox |
| `src/openjarvis/core/` | 9 | 4,156 | Config, registry, types, events, network policy |
| `src/openjarvis/engine/` | 18 | 5,801 | Ollama, llama.cpp, vLLM/MLX/cloud engines |
| `tests/` | 716 | 160,050 | 11,161 collected tests |
| `docs/NICO_*.md` | 12 | 3,074 | Progress, roadmap, architecture, feature matrix, test report/strategy, live verification, security audit, acceptance, baseline |

Packaging: 22 required dependencies, 57 optional extras (inference backends,
memory backends, 22 messaging channels, sandboxes, speech, eval integrations),
Python `>=3.11,<3.14`. Ten CI workflows exist; `ci.yml` runs `ruff check`,
`ruff format --check`, and `pytest -m "not live and not cloud and not hub"` with
a `--cov-fail-under=60` gate.

## 2. Verification status, by evidence type

| Status | Areas |
|---|---|
| **Live on this machine** | Local Ollama inference (`qwen2.5:3b`), semantic memory recall (384-d MiniLM, 0.549 vs 0.275), Windows global hotkey (real `RegisterHotKey` + `WM_HOTKEY`), desktop keyboard/mouse/clipboard, crash recovery (killed daemon restarted in 20 s), mobile PWA backend over real HTTP, TLS `/healthz` round trip, provider repair, task planning (live decomposition `144.0` → `145.0`) |
| **Test-only** | Google writes, GitHub operations, WhatsApp voice notes, Home Assistant automation CRUD, shopping price watch, UPS shutdown, backup rotation, RBAC enforcement, browser download/upload gates, mobile pairing, most of the CLI surface |
| **Unproven** | Anything needing an account, hardware, a phone, a reboot/soak window, or a microphone (see §7) |

`nico health` currently reports **12 ok, 0 warning, 0 failure, 0 skipped** on
this host, including gateway active with auto-approve through low risk, an
audit log, `faster-whisper` + `kokoro` speech backends, and the local model.

## 3. Test evidence (measured today)

```
tests/nico            904 passed, 4 skipped   80 % statement coverage (8,220 stmts)
```

Skipped, all environment-gated and pre-existing: three POSIX file-mode
assertions (`test_backup`, `test_mobile`, `test_remote`) and one live Ollama
embeddings call (this Ollama build answers 501).

Coverage weak spots in the NICO layer:

| Module | Coverage | Note |
|---|---:|---|
| `nico/voice_session.py` | **0 %** | `nico voice` is wired to it, but no test drives a session end to end |
| `nico/dashboard.py` | 31 % | Snapshot assembly largely untested; the endpoint itself is tested |
| `nico/desktop_control.py` | 49 % | Live-verified by hand, thinly covered by tests |
| `nico/power.py` | 65 % | Shutdown path is dry-run by design |
| `nico/cli.py` | 65 % | 66 commands, mostly thin wrappers |

Everything else in `nico/` is 74–100 %, with planner 92 %, recovery 91 %,
memory 90 %, scheduler 94 %, remote 94 %.

Outside `tests/nico`, run the way CI runs it
(`-m "not live and not cloud and not hub"`, `-n 6`):

```
121 failed, 9798 passed, 306 skipped in 364.56s (0:06:04)
```

Failure classes, from the same run plus one representative traceback each:

| Class | Count | Reason |
|---|---:|---|
| Rust extension missing | ~45 | `ModuleNotFoundError: openjarvis_rust` (`tests/memory`, `tests/integration`, `tests/cli/test_ask_context`) |
| POSIX-only assumptions on Windows | ~25 | `0o666` vs `0o600` file modes, `os.setsid` missing, `WinError 193`, PowerShell quoting in `tests/install` |
| Stale or environment-shaped expectations | ~50 | benchmark throughput `0.0 > 0`, `torch`-present assumption in `tests/learning`, capability set drift in `tests/security`, loop-guard timing, notarization preflight, Pearl converter `NoneType` |

No failing test lives in `nico/` or imports it. The 42 `tests/memory` failures
and the capability-set failure were already present when this branch's baseline
was taken; the rest are Windows-specific. Whether they pass on Linux CI was not
verified here (no CI run was available), so that remains an assumption.

## 4. Readiness of this installation

`nico install status` says `ready: no`:

```
[missing] NICO configuration: C:\Users\yatin\.openjarvis\config.toml ([nico] disabled)
[missing] `nico` command shim: C:\Users\yatin\AppData\Local\NICO\bin\nico.cmd
[skipped] Crash recovery watchdog: not running
[skipped] Logon task 'NICO': not registered
[missing] Logon startup entry: ...\Startup\NICO.cmd
```

Consequences, stated as they are:

- NICO runs when invoked from this checkout's `.venv`; it does not start at
  logon and is not supervised right now.
- The watchdog, logon task, Startup entry and shim code all exist and have
  passing tests (37 recovery tests, 46 installer tests), and were live-verified
  earlier in this branch. They are simply not active on this host.
- `install status` and `nico health` disagree about the same config file:
  status reads `[nico] disabled` while `health` reports *"identity: NICO profile
  enabled"*. One of the two is wrong about how "enabled" is derived (see D1).
- The local model is fine: `ollama` reachable, `qwen2.5:3b` installed and fits
  in 9.4 GB available alongside `gemma4:12b`.

The daemon was not running when the audit began (`/health` on
`127.0.0.1:8000` did not answer), so nothing here depended on it.

## 5. Security posture (measured, not asserted)

**Authorization path.** `classify_risk` resolves a tier by tool-name override
(`TOOL_RISK`), then by the highest declared capability (`CAPABILITY_RISK`), and
falls back to `UNKNOWN_TOOL_RISK = MEDIUM`. Auto-approve is `<= LOW` by default,
approvals expire after 900 s, and every decision is written to a Merkle-chained
audit log before the action runs. Live evidence from today's planner run:

```
security_events (14 rows)  tool_executed  gateway tool=calculator agent=- risk=read-only
  args={"expression": "144.0 + 1"}  allow:within auto-approve tier
```

**Enforcement reach.** 23 `ToolExecutor` construction sites cover the CLI
commands, server routes, MCP server, skills, agent runtime builders and the new
planner; only 3 direct `.execute(ToolCall…)` calls exist outside that pattern.

**Weak points found:**

1. 39 of 140 tools declare no `required_capabilities`, so RBAC capability checks
   do not constrain them (their risk tier still applies). The list is mostly
   read-only or local: `calculator`, `think`, `file_read`, memory/retrieval
   tools, `web_search`, `text_to_speech`, plus browser/config tools whose
   capabilities are supplied at runtime.
2. 6 tools have no `TOOL_RISK` entry at all — `channel_list`, `channel_status`,
   `check_permission`, `get_pending_actions`, `memory_index`,
   `record_decision`. They inherit the MEDIUM fallback, which is safe but
   imprecise: `channel_list` is treated as more dangerous than it is, and a
   future tool with a real effect would silently get MEDIUM instead of being
   reviewed.
3. RBAC is off by default (`rbac_enforce` opt-in) and no `security.profile` is
   set; `nico doctor` flags the missing profile itself.
4. `shell=True` appears exactly twice in production code: `tools/shell_exec.py`
   (HIGH risk, `code:execute`, requires confirmation) and
   `security/subprocess_sandbox.py` (the sandbox runner, marked `nosec`). The
   other hits are eval fixtures. No `verify=False`, no `check_hostname=False`.
5. The server binds `127.0.0.1:8000`. `0.0.0.0` appears only in detection code,
   docs and the mobile server's explicit exposure check.
6. No tracked secrets: no `.env` at the repository root, and the only
   "credential" files in git are source modules and an `.env.example`.
7. Audit retention is undocumented and unenforced: there is no pruning or
   rotation of `audit.db` in the code paths reviewed.

## 6. Defects and gaps, ranked

| ID | Finding | Evidence | Impact | Suggestion |
|---|---|---|---|---|
| D1 | Two commands disagree on whether NICO is enabled | `install status` → `[nico] disabled`; `health` → "NICO profile enabled" | An operator cannot tell whether the config is valid | Derive both from the same predicate and test the pair |
| D2 | This host is not installed | `install status` → `ready: no` (4 missing items) | No boot-time start, no supervision | Either run `nico install apply --startup` or state in the docs that this is a dev checkout |
| D3 | `voice_session.py` has 0 % coverage | Coverage run above | `nico voice` end-to-end (mic → STT → reply → TTS) rests on manual testing only | One integration test with injected recorder/player |
| D4 | `dashboard.py` 31 %, `desktop_control.py` 49 % | Coverage run | The two most "live" surfaces are the least unit-tested | Cover snapshot assembly and the input helpers that do not need a real HID |
| D5 | 6 tools missing from `TOOL_RISK`, 39 without capabilities | Registry + gateway dump | Silent MEDIUM fallback; RBAC does not constrain them | Add explicit entries, plus a test that every registered tool has a tier |
| D6 | RBAC off, no security profile | `doctor` warning, `permissions rules` empty | Enforcement is opt-in | Document the default as a deliberate decision, or flip it for `personal` |
| D7 | Non-NICO suite fails on Windows | 121 failed / 9,798 passed / 306 skipped, `tests/core`+`tests/security` sample shows POSIX modes, `os.setsid`, stale capability set | "Green suite" is false outside `tests/nico`; a real regression there would be lost in the noise | Mark POSIX-only tests `skipif os.name != "posix"`, build or optionalise the Rust extension, refresh stale expectations |
| D8 | `openjarvis_rust` is not built | `ModuleNotFoundError` from `_rust_bridge`; `doctor` shows "building" | Rust-backed paths fall back or fail; `tests/core/test_rust_bridge.py` fails | Build the extension in the venv, or make every consumer degrade explicitly |
| D9 | Wrapped `serve` log grows without rotation | `installer.py:701-702` appends with `>>`; `RotatingFileHandler` exists only in `cli/log_config.py` | `server.log` grows forever under the supervisor | Rotate in the wrapper or route the wrapper through the logging config |
| D10 | Audit log has no retention policy | 14 rows today, no pruning code found | Unbounded growth; no stated retention | Document and implement a retention rule |
| D11 | Phase numbering differs between the roadmap and the progress table | Roadmap has 16 `## Phase` sections (its Phase 2 is the gateway); the progress table has 20 rows (row 2 is task planning) | A reader cannot map a roadmap phase to a status row | Renumber the roadmap to the progress table, or add a cross-reference column |

Failure classes behind D7, from the measured run: POSIX file modes asserted on
Windows (`0o666` vs `0o600`, six tests), `os.setsid` missing
(`test_subprocess_sandbox`, five tests), missing Rust module
(`test_rust_bridge`), a stale capability expectation
(`test_capabilities[python]` — the enum has `filesystem:*` and `desktop:input`,
the test's expected set does not), plus `test_boundary_guard` and
`test_builder_skill_identity`. None of them touch `nico/`.

## 7. What is still not proven

| Area | Missing dependency |
|---|---|
| Gmail/Calendar/Drive/Tasks live writes | Google OAuth consent on this host |
| GitHub branches/commits/PRs/reviews | Token + disposable repository |
| WhatsApp send/receive and voice notes | Linked phone |
| Home Assistant automation apply | Reachable instance + token |
| Shopping prices and cart | Amazon PA-API or Flipkart credentials |
| UPS shutdown, external SSD backup | UPS + disk |
| Tailscale remote path | Tailscale client/tailnet |
| PWA install on a phone | Physical device |
| Cold boot, power-loss recovery, multi-hour soak | Reboot/soak window |
| Physical push-to-talk key press starting a recording | Microphone use in this session |
| Declining a checkpoint by hand, Ctrl+C cancellation, agent steps in a plan | Interactive input / managed runtime |
| Ollama embeddings backend | This Ollama build answers 501 for `/api/embed` |

## 8. Recommendations

**P0 — decide what this checkout is.** Either install it
(`nico install apply --startup`, which also writes the `[nico]` section and the
shim) or say in the reports that the machine runs a dev checkout. Then fix D1 so
the two status paths agree.

**P1 — close the test gaps that hide live surface.** A `voice_session`
integration test (D3), dashboard snapshot tests (D4), explicit `TOOL_RISK`
entries with a "every tool has a tier" test (D5), and rotation for the supervised
server log (D9).

**P2 — housekeeping.** Build or explicitly optionalise the Rust extension (D8),
add POSIX skips so the Windows run is honest (D7), refresh the stale capability
test, align the roadmap and progress numbering (D11), and state an
audit-retention policy (D10). CI already enforces `ruff` + coverage ≥ 60 %, so
these are local-environment and documentation debts rather than gate failures.

## 9. How these numbers were produced

```
./.venv/Scripts/python.exe -m pytest tests/nico -q -rs
./.venv/Scripts/python.exe -m pytest tests/nico -q --cov=openjarvis.nico --cov-report=term
./.venv/Scripts/python.exe -m pytest tests --ignore=tests/nico -q -n 6 \
    -m "not live and not cloud and not hub"
./.venv/Scripts/nico.exe health
./.venv/Scripts/nico.exe install status
./.venv/Scripts/nico.exe doctor
./.venv/Scripts/nico.exe permissions rules
```

Registry, tool and capability counts come from `ToolRegistry.items()` and
`ToolSpec.required_capabilities` read in a Python one-liner; the live
authorization evidence is the `security_events` table in
`~/.openjarvis/audit.db`. The unfiltered suite was also attempted and hung on
live/network-marked tests, which is why the CI marker filter above is the
number quoted.

Not measured here: CI results on Linux, any account-backed path, hardware, and
cold-boot or soak behaviour.
