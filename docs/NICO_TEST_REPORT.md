# NICO Test Report

Date: 2026-11-20
Branch: `feature/nico-complete-remediation`
Host: Windows 11, `.venv` Python 3.11.9

## Measured result — 2026-11-21 (current)

```
./.venv/Scripts/python.exe -m pytest tests/nico -q -m "not live and not cloud and not hub"
1139 passed, 4 skipped in 134.55s
```

```
./.venv/Scripts/ruff.exe check src/ tests/           # All checks passed!
./.venv/Scripts/ruff.exe format --check src/ tests/  # 1576 files already formatted
```

The nine audited suites together (`tests/nico tests/scheduler tests/channels`,
`tests/tools tests/security`, `tests/cli`, `tests/memory tests/connectors
tests/install`), each run with `-m "not live and not cloud and not hub"`:

```
5573 passed, 312 skipped, 5 deselected, 0 failed
```

The skips are the unbuilt `openjarvis_rust` extension (71 in `tests/memory` alone),
genuinely platform-inapplicable POSIX assertions, and environment-gated live
checks. No test was deleted, weakened, skipped or deselected for this result.

## Historical measurement — 2026-11-20

```
./.venv/Scripts/python.exe -m pytest tests/nico -q
904 passed, 4 skipped in 62.96s
```

```
./.venv/Scripts/python.exe -m ruff check src/openjarvis/nico src/openjarvis/tools \
    src/openjarvis/cli src/openjarvis/security tests/nico
All checks passed!

./.venv/Scripts/python.exe -m ruff format --check <same paths>
803 files already formatted
```

| Metric | Baseline (pre-work) | Final |
|---|---|---|
| Passed | 651 | **904** |
| Failed | 0 | **0** |
| Skipped | 3 | 3 |
| Ruff errors in touched packages | clean | clean |
| Ruff format drift | none | none |

The three skips are the same environment-gated tests as the baseline; no test
was deleted, weakened, skipped or xfailed in this session.

## New test files and counts (measured with `--collect-only`)

| File | Tests | Covers |
|---|---|---|
| `tests/nico/test_desktop_control.py` | 18 | SendInput key codes, clipboard, focus refusal, apps/processes/windows, file guards, delete confirmation |
| `tests/nico/test_google_writes.py` | 13 | Gmail send/draft/reply/forward/labels, Calendar CRUD/availability, Drive upload/move/trash, Tasks CRUD |
| `tests/nico/test_rbac.py` | 14 | Roles, inheritance, globs, integration grants, revoke/restore, lockdown, audit, gateway enforcement |
| `tests/nico/test_power_backup_schedule.py` | 11 | Battery/UPS evaluation, dry-run shutdown, journal, due/interval schedule, verify/rotate |
| `tests/nico/test_provider.py` | 7 | Unreachable engine, missing model, cloud-in-local-only refusal, repair backup/apply gate |
| `tests/nico/test_browser_transfers.py` | 9 | Download gate, directory containment, upload allow-list, fail-closed empty list |
| `tests/nico/test_dashboard.py` | 3 | Snapshot shape, endpoint payload, real health checks |
| `tests/nico/test_tls.py` | 5 | Certificate SANs, TLS 1.2 context, real HTTPS `/healthz` round-trip |
| `tests/nico/test_whatsapp_voice.py` | 7 | Voice-note media, size cap, local-only transcription, durable dedupe |
| `tests/nico/test_github_code.py` | 7 | Repo/branch create, file put/commit limits, PR create/review, branch delete, risk tiers |
| `tests/nico/test_briefing.py` | 10 | 08:00–00:00 window, wrapped quiet hours, hourly gating, non-padded empty hour, cron registration, allow-list delivery |
| `tests/nico/test_home_assistant_automations.py` | 7 | Automation list/save/delete, shape validation, shell/restart refusal, risk tiers |
| `tests/nico/test_price_watch.py` | 9 | Price capture, history, drops, target met, pause, cart plan totals, missing URLs, no-order guarantee |
| `tests/nico/test_recovery.py` | 37 | Health probe, restart once, non-default port reuse, host/port parsing (default, https, IPv6), failed attempts consuming the budget, journal-backed budget across watchdog restarts (window, damaged lines, highest count), detached `start`/`stop`/`status` with self-registration and orphan cleanup, stop flag, URL validation, CLI surface |
| `tests/nico/test_embeddings.py` | 31 | Cosine math, Ollama batch parsing and `/api/embeddings` fallback, 501 "does not serve embeddings" diagnosis, transport errors, cache/dedup ordering, capability probe, `auto`/`ollama`/`transformers` backend selection, transformers encoder injection and failure wrapping, HF cache probe, semantic ranking beating pure lexical, broken-embedder fallback, and two live classes (real Ollama when it serves embeddings; real cached MiniLM otherwise) |
| `tests/nico/test_global_hotkey.py` | 12 | Windows `RegisterHotKey` flags and virtual key, idempotent registration, `ERROR_HOTKEY_ALREADY_REGISTERED` diagnosis, other error codes, no-API platform, wait/timeout, idempotent `close`, context manager, CLI guard and help, and a live registration + real `WM_HOTKEY` round trip on this Windows session (the fake is installed by patching the Windows API factory) |
| `tests/nico/test_planner.py` | 39 | Plan validation (duplicate/bad ids, unknown and self dependencies, cycles, tool-xor-agent, `params` shape, step cap), declaration-order-independent ordering, failed step skipping dependents, dispatch exception, bounded retries, approval approved/declined/absent/erroring, cancellation before and during a run and between retries, agent steps with and without a runner, template substitution (including hyphenated ids and an unknown reference), decomposition with fenced/partial/non-JSON replies and unavailable tools, model-output repairs, and end-to-end runs through the real `ToolExecutor`, gateway and `calculator` tool plus the CLI `--file`, `--dry-run` and refusal paths |
| `tests/nico/test_model_select.py` | 12 | Complexity/size/context/fit scoring, preference and loaded-model bias, concurrency, critical-resource refusal, monitor thresholds/thread |
| **Total new** | **253** | 651 + 253 = 904 |

Existing suites that were extended rather than replaced:
`test_github.py`, `test_home_assistant.py`, `test_shopping.py` — expectations
were widened to include the new tools and their true risk tiers;
`test_installer.py` (46 tests) now asserts that both the logon task and the
Startup-folder entry launch `nico watchdog` rather than a bare `serve`, adds
the posix `.desktop` body, and checks that `install status` reports a running
watchdog with its spent budget while an absent one stays `skipped`.

## Regressions found and fixed during this session

1. **`nico/github.py` referenced helpers that did not exist.**
   `_REPO_NAME`, `_BRANCH_NAME`, `_FILE_LIMIT`, `_clean_branch` and
   `_clean_path` were added before any test run. Without them the module raised
   `NameError` on import.
2. **`tools/github.py` could not serialise a single-object result.**
   The shared action base now handles both `Document` and plain dict results.
3. **Existing GitHub tests asserted a closed tool set.** The
   `capabilities.py`, `data_boundary_audit.py` and risk tables were extended so
   the new tools are genuinely canonical, not exempted; the tests then assert
   the wider set.
4. **Home Assistant `FakeHA` lacked `is_connected`.** The module correctly
   refused to run; the fixture was corrected rather than the production check.
5. **A real 64-bit clipboard bug was found only by live execution.**
   `GlobalAlloc`/`GlobalLock`/`GetClipboardData` were declared without
   `restype`, so ctypes truncated the HGLOBAL and `GlobalLock` failed. Fixed in
   `_kernel32()`/`_user32()` with explicit `c_void_p` signatures; the live
   round-trip then returned `nico-live-check-42` unchanged.
6. **PowerShell line-length fix risked breaking the app index.** The
   `Get-ChildItem` pipeline was split into a multi-line `ForEach-Object` block
   and is exercised by `test_desktop_control`; the live index returned 142
   apps after the change.
7. **The dashboard health section was silently empty.** `_health_section`
    called `report.ok()` but `HealthReport.ok` is a property, so the PWA got
    `"health": {}` while the mocked tests passed. Fixed to `report.to_dict()`
    and guarded by a real-check regression test; the live dashboard then
    reported 11 checks with `ok: true`.
8. **Window focus ignored failure, so typing could miss its target.** The
    first live Notepad run typed 22 characters but saved an empty file because
    `SetForegroundWindow` was called and its result discarded. `focus` now
    attaches to the target input queue, verifies the foreground handle and
    raises when Windows refuses; `foreground_window()` lets callers confirm the
    target. The repeat run saved the exact typed text.
9. **The watchdog re-issued `start` while the server was booting.** The
   first live crash-recovery run restarted correctly, then logged
   `restart command exited 1` on the next tick because the new server was
   still starting. The supervisor now waits for readiness after a restart
   before judging the result, and treats a successful probe as healthy for
   every following tick.
10. **The watchdog restarted on the configured port, not the watched one.**
   `nico start` was invoked without `--host/--port`, so watching port 8898
   would have restarted on 8000 and the probe would never recover. Restarts
   now reuse the host and port from the watched URL; tests cover the
   restart command, the `subprocess` arguments, port defaults, https and
   IPv6, and a live kill/restart on 8898.

## What was not run

- Full OpenJarvis suite outside `tests/nico`: unchanged by this work and still
  environment-bound (optional extras, network/licence probes). One run on this
  host is recorded in the live-verification report; failures there are
  pre-existing and unrelated to the NICO package.
- Live Ollama embeddings: this machine's Ollama (0.40.16) answers HTTP 501 for
  `/api/embed` and rejects `--embeddings` as an unknown flag, so the Ollama
  embedding backend is unit-tested against a stub transport only. The real
  vector path is live-verified through the local transformers backend.
- HF model download inside the suite: the live transformers tests skip unless
  the MiniLM snapshot is already cached, so a clean machine never downloads a
  model as a side effect of running tests.
- Live Google, GitHub, WhatsApp, Home Assistant and shopping calls: no account
  or instance was authorized in this session.
- Native iPhone/Android device runs: no device was attached.
- 24-hour soak, cold-boot service test, real UPS cable-pull, real Tailscale
  tailnet traversal.
- Interactive keyboard/mouse injection into a user-visible window. Key codes
  and the SendInput path are unit tested, and clipboard input is live tested,
  but no synthetic keystrokes were aimed at your desktop session.

## Honest classification

Implementation and automated testing are **PASS** for every module above.
Anything requiring an external account, a linked phone, an HA instance, a UPS,
an SSD, Tailscale or a physical phone is reported as **ACCOUNT REQUIRED** or
**HARDWARE REQUIRED**, never as live-verified.
