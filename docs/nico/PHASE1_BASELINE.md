# NICO Phase 1 — Baseline

Captured before any Phase 1 code change, on the developer workstation.
Every number here was measured in this checkout, not copied from an earlier report.

## Environment

| Item | Value |
| --- | --- |
| Repository | `C:\Users\yatin\Pictures\OpenJarvis-main` |
| Branch | `feature/nico-complete-remediation` |
| HEAD at baseline | `f33cbbc` — "Audit the current NICO tree and report what is actually true of it" |
| Working tree | clean (no modified or untracked files) |
| Interpreter | `.venv/Scripts/python.exe`, Python 3.11.9 |
| Project requirement | Python `>=3.11,<3.14` |
| Operating system | Windows (win32), Git Bash |

Baseline test command and result:

```text
./.venv/Scripts/python.exe -m pytest tests/nico
904 passed, 4 skipped in 75.25s
```

## User configuration captured at baseline

`C:\Users\yatin\.openjarvis\config.toml` (secrets not read, not printed):

```toml
[engine]
default = "ollama"
model = "qwen2.5:3b"

[nico]
local_only = true
mobile_enabled = true
# `enabled` is absent
```

No NICO shim, startup task, systemd unit or watchdog was installed at baseline.

## Defects that define Phase 1

### D1 — `install status` and `health` disagreed

```text
nico install status  -> config check "missing": no `[nico] enabled` in the file
nico health          -> config fine, because is_nico_identity()/activate_identity()
                        had already forced enabled=True on the loaded config
```

Root cause: the installer judged the raw TOML `[nico] enabled` key, while health
judged the *loaded* configuration that the identity activation had mutated. The
two commands therefore described two different objects.

### D2/D3/D4 — carried over from `docs/NICO_FULL_AUDIT.md`

Local-first engine contract, truthful embeddings, simplified hotkey and planner
behaviour were already remediated and committed before this baseline.

### D5 — tool risk and capability classification (measured)

| Measurement | Baseline value |
| --- | --- |
| Registered tools | 140 |
| Tools with an explicit `TOOL_RISK` tier | 128 |
| Tools relying on the MEDIUM fallback | **12** |
| Tools with a canonical capability declaration (`DEFAULT_TOOL_CAPABILITIES`) | 140 |
| Tools whose `ToolSpec.required_capabilities` is empty (floor only) | **39** |
| `channel_list` / `channel_status` canonical capability | `system:admin` (over-privileged, read-only tools) |

### D5b — execution paths (measured)

| Measurement | Baseline value |
| --- | --- |
| `ToolExecutor(...)` construction sites | 23 |
| `.execute(ToolCall)` calls through those executors | 8 |
| Tool bodies invoked directly, bypassing the gateway | **2** (`nico/briefing.py` digest collection, `agents/hybrid/_base.py` Tavily search) |
| Sanctioned delegate | 1 (`agents/tool_resolver.py` wraps the executor) |

### D6 — security profiles and RBAC

`security.profile` accepted `personal`, `shared`, `server`. There was no
`development`, `supervised` or `restricted` preset, and RBAC enforcement was
decoupled from the profile, so a "supervised" deployment had no way to state
"the gateway and an audit log are mandatory".

While reproducing D6 the gateway was found to always fail closed for remote
subjects: `current_subject()` was called as a plain function although it is a
`ContextVar` holding a *string*, so every RBAC lookup used the ContextVar object
itself as the subject and never matched a user.

### Audit, retention and doctor gaps

* No retention policy, no prune command, no chain verification CLI.
* Executor results (including exceptions) were not audited.
* `doctor` had no NICO configuration, tool-coverage, approval, audit, install or
  logging checks.
* Supervised logs had no rotation: a long-running `serve` or watchdog grew
  `server.console.log` without bound.

## Reproduce the baseline

```bash
git switch feature/nico-complete-remediation
./.venv/Scripts/python.exe -m pytest tests/nico -q        # 904 passed, 4 skipped
./.venv/Scripts/python.exe -c "import openjarvis.tools; \
  from openjarvis.core.registry import ToolRegistry as R; print(len(R.keys()))"
# 140
```

Post-change measurements are in `PHASE1_IMPLEMENTATION_REPORT.md`.
