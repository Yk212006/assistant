# NICO Baseline Audit (Phase 0)

Audit of the OpenJarvis foundation before any NICO change was applied.

- Repository: `C:\Users\yatin\Pictures\OpenJarvis-main`
- Baseline commit: `6cb61b9` (`Track remaining folder contents`), branch `main`
- Audit date: 2026-11-18
- Host: Windows 11, Intel Core i5-1155G7, 15.7 GB RAM

> **Important:** the folder was not a git repository when this assignment began.
> It was initialised and pushed to `https://github.com/Yk212006/assistant.git`
> in the preceding session, so `6cb61b9` is the *content baseline* — the
> unmodified OpenJarvis source tree, not an upstream history.

## 1. Toolchain actually present

| Tool | Version | Status |
|---|---|---|
| Python | 3.11.9 | present |
| uv | 0.13.9 | present |
| Node.js | 24.22.0 | present |
| npm | 11.19.1 | present |
| Rust / cargo | **not installed** | **blocked** — PyO3 extension and Tauri desktop cannot be built on this machine |
| Ollama | 0.40.16 | present and serving on `127.0.0.1:11434` |
| Installed local models | `qwen2.5:3b` | present (the requested `qwen3.5:4b` is **not** installed) |

`pyproject.toml` requires Python `>=3.11,<3.14`, so 3.11.9 is supported.

## 2. Dependency and packaging map

| Area | Finding |
|---|---|
| Build backend | `hatchling` + `hatch-vcs` (version from git tags; falls back to `0.0.0+unknown`) |
| Runtime deps | `click`, `httpx`, `aiohttp`, `openai`, `rich`, `psutil`, `croniter`, `tomlkit`, `tzdata`, `websockets`, `python-telegram-bot`, … |
| Optional extras | `dev`, `server`, `desktop`, `speech`, `voice`, `browser`, `channel-*`, `memory-*`, `security-signing`, `sandbox-*`, … |
| Native extension | `rust/crates/openjarvis-python` (PyO3), installed through the `desktop-native` dependency group |
| Console scripts before NICO | `jarvis = openjarvis.cli:main`, `openjarvis-eval = openjarvis.evals.cli:main` |
| Environment used for tests | `uv sync --extra dev` → `.venv` (Python 3.11.9) |

The `server` extra (`fastapi`, `starlette`, `uvicorn`, `pydantic`) was **not**
installed, so any test importing those fails at collection. This is an
environment limitation, not a code defect.

## 3. Source inventory

`src/openjarvis/` contains **691 Python modules** across 34 packages:

| Package group | Responsibility |
|---|---|
| `core/` | config dataclasses (2,582 lines), paths, registry, events, credentials, types |
| `agents/` | agent harnesses (`simple`, `orchestrator`, `native_react`, `operative`, `monitor_operative`, `deep_research`, `native_openhands`, …) |
| `tools/` | 39 tool modules registered through `@ToolRegistry`, dispatched by `ToolExecutor` |
| `engine/` | inference engines (`ollama`, `vllm`, `sglang`, `llama_cpp`, `mlx`, `lmstudio`, …) |
| `security/` | guardrails, PII/secret scanners, capability RBAC, taint tracking, injection scanner, SSRF, audit log (Merkle chain), file policy, subprocess sandbox |
| `memory/`, `sessions/`, `traces/` | memory backends, session store, trace collection |
| `scheduler/`, `workflow/`, `daemon/` | persistent scheduling, workflows, background daemon |
| `connectors/`, `channels/` | Gmail/Calendar/Drive/Tasks-style connectors and 20+ messaging channels (incl. a WhatsApp Baileys bridge) |
| `speech/` | STT/TTS adapters (`faster-whisper`, Kokoro), wake word, voice I/O |
| `server/`, `a2a/`, `mcp/` | HTTP API, agent-to-agent protocol, MCP adapter |
| `cli/` | 55 CLI modules behind a single Click group (`cli/__init__.py`, 221 lines at baseline) |
| `sandbox/`, `skills/`, `learning/`, `evals/`, `operators/`, `mining/`, `recipes/`, `prompt/`, `intelligence/` | supporting subsystems |

Key extension points identified for NICO:

1. **`ToolExecutor.execute()`** (`tools/_stubs.py`) — the single dispatch path all
   agent tool calls go through. This is where a universal gate must live.
2. **`security/runtime.py`** — `wire_agent_security()`, `execute_secured_tool()`,
   `authorize_secured_operation()` centralise security wiring for direct
   operations.
3. **`core/config.py::load_config()`** — one cached entry point for every
   subsystem; the right place to apply a product profile.
4. **`security/audit.py::AuditLogger`** — existing append-only, hash-chained
   SQLite audit log; reusable for permission decisions.
5. **`security/capabilities.py`** — existing RBAC floor plus
   `canonical_tool_capabilities()`; reusable but coarser than the required
   five-tier risk model.
6. **`cli/__init__.py`** — a single Click group; a second console script can
   reuse it verbatim instead of duplicating commands.
7. **`agents/_stubs.py::ToolUsingAgent`** — constructs `ToolExecutor` itself,
   so a process-wide default gateway is needed to cover it.

No new orchestration engine, tool registry or configuration system was needed.

## 4. Baseline test run

Command (documented project procedure):

```
uv sync --extra dev
uv run pytest tests/ -q -n 4 -p no:cacheprovider
```

**Result:** the full run was interrupted at 97 % (the session's runner
restarted mid-run and the xdist workers were stopped); its summary line was
therefore not produced. The run showed ~2,900+ passes, a small number of
skips, and a handful of failures concentrated in Windows-specific areas.

To get a precise, comparable number, a clean worktree of commit `6cb61b9` was
created (`.baseline-tree`) and the four most NICO-relevant suites were run
against **unmodified** code:

```
tests/cli tests/tools tests/security tests/core
```

| Baseline (`6cb61b9`, unmodified) | Count |
|---|---|
| failed | **61** |
| passed | **2,790** |
| skipped | **188** |
| wall time | 189 s |

### Pre-existing failure categories (all reproduced on unmodified code)

| Suite | Cause |
|---|---|
| `tests/security/test_subprocess_sandbox.py` (7) | POSIX process-group/sandbox semantics on Windows |
| `tests/security/test_file_permissions.py` (6) | `0700/0600` POSIX mode assertions; Windows ACLs differ |
| `tests/core/test_credentials.py::test_file_permissions` | same POSIX mode assumption |
| `tests/core/test_rust_bridge.py::test_returns_rust_module` | PyO3 extension not built (no Rust toolchain) |
| `tests/cli/test_daemon_identity.py` (~33) | `psutil` process-identity/tick assertions under this Windows host |
| `tests/cli/test_model_convert.py` (3) | symlink creation requires privileges on Windows |
| `tests/cli/test_memory_cmd.py` (5), `test_ask_context.py` (2), `test_scan.py` (1) | optional memory/embedding extras are not installed |
| `tests/cli/test_config_utf8.py` (2), `test_standalone_security.py` (1) | environment-dependent assertions in unmodified code |
| `tests/cli/test_preset_bind.py` (collection) | `starlette` not installed (`server` extra) |

No baseline failure was caused by, or repaired as part of, the NICO work.

## 5. Baseline functionality confirmed by the run

- Configuration system loads TOML, migrates legacy keys, expands security
  profiles, and validates dotted config keys.
- Tool registry + `ToolExecutor` dispatch, rate limiting, capability RBAC,
  taint tracking and injection fencing work (2,790 passing tests).
- CLI group registers all 40+ subcommands and the `scan` bootstrap path.
- Audit log writes and verifies its Merkle chain.

## 6. Gaps identified for NICO

1. No product identity: branding, banner and entry point are OpenJarvis only.
2. No five-tier risk model; `requires_confirmation` is a single boolean and is
   inert unless an interactive callback exists (agents are non-interactive by
   default, so sensitive tools simply fail rather than requesting approval).
3. No persisted, expiring, single-use approval records tied to an action
   fingerprint, and no standing deny/allow rules or revocation scopes.
4. No unified health check that distinguishes "not measured" from "passing".
5. No enforcement that cloud inference is refused in local-first mode.
6. Rust extension and desktop shell cannot be built on this host.

Those six gaps are the scope taken on in Phases 1 and 2.
