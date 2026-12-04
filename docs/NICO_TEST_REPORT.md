# NICO Test Report

Date: 2026-11-20
Branch: `feature/nico-complete-remediation`
Host: Windows 11, `.venv` Python 3.11.9

## Measured result — 2026-11-22, shell parity, deterministic pruning and archive recovery (current)

This pass closed the four Rust `shell_exec` implementation gaps, replaced the
timed cross-process prune race with forced-order tests, and added recovery for
archive temporaries abandoned by a hard crash.

```
./.venv/Scripts/python.exe -m pytest tests/nico tests/security tests/channels tests/scheduler tests/tools tests/cli tests/memory tests/connectors tests/install -q -rs -p no:cacheprovider -m "not live and not cloud and not hub"
5810 passed, 126 skipped, 5 deselected, 0 failed in 1236.22s (0:20:36)
```

```
./.venv/Scripts/python.exe -m pytest tests/memory -q -rs -p no:cacheprovider
260 passed, 9 skipped in 15.24s

./.venv/Scripts/python.exe -m pytest tests/core -q -rs -p no:cacheprovider
328 passed, 2 skipped, 0 failed in 30.45s

./.venv/Scripts/ruff.exe check src/ tests/           # All checks passed!
./.venv/Scripts/ruff.exe format --check src/ tests/  # 1579 files already formatted
```

| Scope | Result | Note |
|---|---|---|
| Nine audited suites | **5810 passed, 126 skipped, 5 deselected, 0 failed** | was 5779 / 129 |
| `tests/tools/test_shell_exec.py` | **40 passed, 0 skipped** | was 21 passed / 4 skipped |
| `cargo test -p openjarvis-tools shell` | **14 passed, 0 failed** | new Rust coverage |
| `tests/security/test_audit_prune_deterministic.py` | **6 passed** | new |
| `tests/security/test_audit_orphan_cleanup.py` | **6 passed, 1 skipped** | new; the skip is a host that cannot create symlinks |
| `tests/security/test_audit_prune_multiprocess.py` | 4 passed | unchanged, re-measured |
| `tests/nico/test_maintenance.py` | 13 passed | unchanged |
| `tests/core` | 328 passed, 2 skipped, 0 failed | unchanged |
| `tests/memory` | 260 passed, 9 skipped | unchanged |

The 126 skips break down as: **51** symlink-privilege skips (46 "filesystem does
not permit creating symlinks", 2 needing Developer Mode, 1 new orphan-cleanup
symlink case, 1 "symlink permission semantics differ on Windows", 1 directory
symlink); **44** POSIX-only installer/shell/file-semantics skips on Windows (27
quickstart, 9 uninstall shell script, 3 POSIX file modes, 3 "Unix permission bits
are not checked on Windows", 1 `os.setsid`, 1 bash-writer); **10** Ollama
`nomic-embed-text` checks (9 need the model, 1 returns HTTP 500); **9** optional
memory backends (`faiss`, `colbert-ai`, `colbert`, `sentence-transformers`); **6**
"native Windows uses the PowerShell installer"; **2** knowledge-store checks with
no indexed data; **4** others (in-memory WebChat, Gmail credentials, missing
`textual`, Linux procfs). Sum: 126.

**No Rust `shell_exec` skip remains.** The four former skips now pass against the
rebuilt extension, and `shell_exec` does not appear in the `-rs` summary of this
run. Against 129 skips: those four are gone and one was added (the orphan-cleanup
symlink test, which cannot run where symlinks cannot be created).

Passed went from 5779 to 5810 (+31): +19 in `tests/tools/test_shell_exec.py`
(4 previously skipped plus 15 new), +6 deterministic pruning, +6 orphan cleanup.

History, kept as measured: 5779 / 129 (same day, after the BM25 bindings and the
Windows DACL assertion), 5755 / 134 (same day, before them), 5577 / 312
(2026-11-21).

## Measured result — 2026-11-22, after the BM25 bindings and the Windows permission fix (superseded)

The PyO3 `BM25Memory` `delete()`/`clear()` gap and the Windows credential
permissions test were both closed in this pass; details are in
`NICO_RUST_BACKEND.md` and in the credentials section below.

```
./.venv/Scripts/python.exe -m pytest tests/nico tests/security tests/channels tests/scheduler tests/tools tests/cli tests/memory tests/connectors tests/install -q -rs -p no:cacheprovider -m "not live and not cloud and not hub"
5779 passed, 129 skipped, 5 deselected, 0 failed in 829.86s (0:13:49)
```

```
./.venv/Scripts/python.exe -m pytest tests/memory -q -rs -p no:cacheprovider
260 passed, 9 skipped in 8.69s

./.venv/Scripts/python.exe -m pytest tests/core -q -rs -p no:cacheprovider
328 passed, 2 skipped in 26.24s
```

```
./.venv/Scripts/ruff.exe check src/ tests/           # All checks passed!
./.venv/Scripts/ruff.exe format --check src/ tests/  # 1577 files already formatted
```

The 129 skips break down as: **50** symlink-privilege skips; **44** POSIX-only
installer/shell/file-semantics skips on Windows (27 quickstart, 9 uninstall shell
script, 3 POSIX file modes, 3 "Unix permission bits are not checked on Windows",
1 `os.setsid`, 1 bash-writer); **10** Ollama `nomic-embed-text` checks; **9**
optional memory backends (`faiss`, `colbert-ai`, `sentence-transformers`); **6**
"native Windows uses the PowerShell installer"; **4** real Rust `shell_exec`
surface gaps (no timeout, no env isolation, no `env_passthrough`, no output
truncation); **2** knowledge-store checks with no indexed data; **1** each for
in-memory WebChat, Gmail credentials, the missing `textual` package and Linux
procfs start times. Sum: 129.

**No skip is a Rust build, import or memory-binding skip.** Against the earlier
134, five skips disappeared and 24 tests started passing: the 4
`tests/memory/test_storage_suite.py` `[bm25]`/`[hybrid]` delete/clear
parametrizations, plus the 20 tests in `tests/memory/test_bm25.py` that a stale
module-level `importorskip("rank_bm25")` had been hiding (12 pre-existing, 8
added here).

The 4 remaining Rust-related skips are a different surface and were not touched:
`tests/tools/test_shell_exec.py` skips four cases because the Rust shell tool has
no timeout, no environment isolation, no `env_passthrough` and no output
truncation. They are genuine implementation gaps, documented as follow-up work,
not memory-backend gaps. **(Superseded later the same day: all four were closed
and now pass — see the current section above.)**

### Credential file permissions (Windows)

`tests/core/test_credentials.py::test_file_permissions` previously failed with
`assert '0o666' == '0o600'`. The cause is not a weak implementation: the test
asserted POSIX mode bits on a platform that has none. `os.chmod` on Windows only
toggles the read-only attribute, so `0o600` is not expressible as a mode; the
application's real guarantee there is a DACL. `openjarvis.security.file_utils`
already rewrote that DACL with `icacls` (`/inheritance:r /grant:r *<current-user-SID>:F`),
so the file was private while its mode bits still read `0o666`.

The test now asserts the platform's actual guarantee, and no security property
was relaxed:

| Platform | Assertion |
|---|---|
| POSIX | `stat.S_IMODE(st_mode) == 0o600` |
| Windows | the DACL read back with `Get-Acl` contains **no** broad well-known principal (`S-1-1-0`, `S-1-5-32-545`, `S-1-5-11`, `S-1-5-32-546`) and **does** contain the current user's SID. If the DACL cannot be read the test fails — it never skips |

Measured DACL for a credential file written by `save_credential` on this host:

```
posix-mode-bits (oct): 0o666
current SID:            S-1-5-21-1764562339-3338156724-1731266570-1001
DACL SIDs:             ['S-1-5-21-1764562339-3338156724-1731266570-1001']
broad SIDs present:     []
acl_is_private:         True
icacls:                 ...\credentials.toml YATINKUMAR\yatin:(F)
```

New coverage in `tests/core/test_credentials.py`: permissions survive a second
`save_credential` rewrite; a pre-existing `0o644`/broad-ACL file is corrected; a
`.corrupt-*` backup is rewritten owner-only as well (production change: the
backup path now uses `restrict_permissions` instead of `os.chmod`, which on
Windows means the DACL is rewritten rather than a read-only flag set); rejected
saves never echo the secret value into the exception. `tests/core` is now
**328 passed, 2 skipped, 0 failed**.

## Measured result — 2026-11-22, native backend only (superseded)

The `openjarvis_rust` PyO3 extension was built from source on this host
(Rust 1.89.0, MSVC 14.44.35207, Windows SDK 10.0.26100) and installed into
`.venv`; toolchain, command and artifact are in `NICO_RUST_BACKEND.md`.

```
./.venv/Scripts/python.exe -m pytest tests/nico tests/security tests/channels tests/scheduler tests/tools tests/cli tests/memory tests/connectors tests/install -q -rs -p no:cacheprovider -m "not live and not cloud and not hub"
5755 passed, 134 skipped, 5 deselected, 0 failed in 759.95s (0:12:39)
```

```
./.venv/Scripts/python.exe -m pytest tests/memory -q -rs -p no:cacheprovider
236 passed, 14 skipped in 14.04s
```

```
./.venv/Scripts/ruff.exe check src/ tests/           # All checks passed!
./.venv/Scripts/ruff.exe format --check src/ tests/  # 1577 files already formatted
```

The 134 skips break down as: **50** symlink-privilege skips; **49** Windows
platform skips (43 POSIX-only installer/shell/permission tests and 6 "native
Windows uses the PowerShell installer"); **10** optional memory backends
(`faiss`, `colbert-ai`, `rank_bm25`, `sentence-transformers`); **10** Ollama
`nomic-embed-text` checks; **4** BM25 PyO3 binding skips (`delete()`/`clear()` not
exposed); **2** knowledge-store checks with no indexed data; **1** in-memory
WebChat channel case; **1** Gmail-credentials case.

**No remaining skip is a Rust build or import skip**: `openjarvis_rust` does not
appear once in the skip summary, against 186 Rust-path skips previously. Of those
186, **178 now pass** (5755 − 5577) and **4 remain skipped** as the genuine BM25
binding gap; the arithmetic balance of 4 is accounted for by tests that now skip
for a platform reason (symlink/POSIX) instead of the Rust import guard, so the old
186 cannot be re-derived one-for-one from this run.

The four BM25 skips are a real API gap, not a build failure: the core crate's
`BM25Memory` implements `delete`/`clear`, while `PyBM25Memory` in
`rust/crates/openjarvis-python/src/storage.rs` exposes only
`backend_id`/`store`/`retrieve`/`count`. No skip condition or test was changed.

`tests/memory` moved from **179 passed / 71 skipped** to **236 passed / 14
skipped**; its remaining 14 are the 10 optional backends plus the 4 BM25 binding
gaps. The 10 optional-backend skips remain a separate, non-Rust category.

## Measured result — 2026-11-21 (superseded)

```
./.venv/Scripts/python.exe -m pytest tests/nico -q -m "not live and not cloud and not hub"
1139 passed, 4 skipped in 134.55s
```

```
./.venv/Scripts/ruff.exe check src/ tests/           # All checks passed!
./.venv/Scripts/ruff.exe format --check src/ tests/  # 1577 files already formatted
```

The nine audited suites together (`tests/nico tests/scheduler tests/channels`,
`tests/tools tests/security`, `tests/cli`, `tests/memory tests/connectors
tests/install`), each run with `-m "not live and not cloud and not hub"`:

```
5577 passed, 312 skipped, 5 deselected, 0 failed
```

The 312 skips break down as: **186** Rust-path skips for the unbuilt
`openjarvis_rust` extension (106 in `tests/tools` + `tests/security`, 19 in
`tests/cli`, 61 in `tests/memory`); **10** optional memory backends in
`tests/memory` (`faiss`, `colbert-ai`, `rank_bm25`, `sentence-transformers`)
that are not installed; **50** symlink-privilege skips; **38** POSIX-only
installer/script skips; **11** platform POSIX bits; **10** Ollama
`nomic-embed-text` checks; and **7** other environment-gated skips.

`tests/memory` alone is **179 passed, 71 skipped** — 61 Rust-related and 10
optional backends — not 71 Rust tests. No test was deleted, weakened, skipped
or deselected for this result.

Cross-process retention is covered by
`tests/security/test_audit_prune_multiprocess.py` (4 tests). Two independent
operating-system processes (`spawn`, not fork) open their own SQLite
connections, are released on a shared barrier and prune the same 40-row prefix;
the test repeats that race ten times and checks the surviving chain, the
retained rows, every archived row hash, the single retention anchor and the
unique constraint after each run. Two further tests terminate a pruner with
`os._exit` — once after the archive is published and once before — and prove the
next process recovers without data loss; a third holds an exclusive SQLite lock
in another process and proves a prune waits instead of corrupting.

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

## Fourth pass — independent review and archive inspection (measured 2026-11-22)

This section supersedes the third-pass numbers above for *current* status; the
earlier measurements are kept as history.

Scope of this pass: an independent review of the audit prune/archive-recovery
protocol (lease lifecycle, transaction boundaries, path safety, time-of-check to
time-of-use), platform verification of the POSIX shell path, and a read-only
archive inspector. Review conclusions are in `NICO_IMPLEMENTATION_PROGRESS.md`
and `NICO_RUST_BACKEND.md`.

### Measured — focused

| Command | Result |
|---|---|
| `cargo test -p openjarvis-tools shell` | **14 passed**, 0 failed (3.95 s) |
| `pytest tests/security/test_audit_archives.py` | **30 passed** (16.67 s) |
| `pytest tests/security/test_audit_retention.py` | **14 passed** (was 8) |
| `pytest tests/security/test_audit_orphan_cleanup.py` | **7 passed, 1 skipped** (symlink, host limitation) |
| `pytest tests/security` + `tests/nico/test_maintenance.py` + `tests/tools/test_shell_exec.py` | **957 passed, 37 skipped, 1 failed** on the first run — the failure was the process-tree test, traced to `cmd /C` splitting a multi-line script; it passes after the fix (below) |
| `pytest tests/tools/test_shell_exec.py -k descendant` | **1 passed** (15.39 s), Windows `taskkill /F /T` path |
| `cargo +1.89 clippy -p openjarvis-tools -p openjarvis-python --all-targets` | exit 0, one pre-existing `nom v1.2.4` future-incompatibility note |
| `rustfmt --edition 2021 --check` on both Rust files | clean (no output) |
| `ruff check src/ tests/` | All checks passed |
| `ruff format --check src/ tests/` | 1581 files already formatted |

### Measured — regression

```
pytest tests/nico tests/security tests/channels tests/scheduler tests/tools \
       tests/cli tests/memory tests/connectors tests/install \
       -q -rs -p no:cacheprovider -m "not live and not cloud and not hub"

5848 passed, 126 skipped, 5 deselected, 0 failed in 911.61s (0:15:11)
```

| Scope | Third pass | Fourth pass | Difference |
|---|---|---|---|
| Nine audited suites | 5810 / 126 / 5 / 0 | **5848 / 126 / 5 / 0** | +38 passed, same skips |
| `tests/core` | 328 / 2 / 0 | **328 / 2 / 0** in 46.41 s | unchanged |
| Rust shell tests | 14 | **14** | unchanged |

The +38 is accounted for exactly: 30 archive-inspector tests, 6 retention
regression tests, 1 orphan-cleanup test and 1 process-tree test. No skip was
removed, added or relaxed.

### Horse-trading check on the process-tree test

The first version passed a multi-line `python -c` script through `cmd /C`, which
splits at the newlines; the tool reported exit 0 and the test failed honestly
("the descendant never started"). The command now spawns a script file instead,
so the test cannot pass without the descendant having taken its lock.

### What this does not show

- POSIX shell termination: never compiled or run here (no WSL, no container, no
  POSIX host; a Linux cross-check stops at `rusqlite`'s C build script).
- No soak, no reboot, no real power loss, no second Windows account.
- Retention mechanics are tested against local SQLite files only; no network
  filesystem was exercised, where `os.replace` is not guaranteed atomic.

## Fifth pass — retention diagnostics and health integration (measured 2026-11-22)

This section supersedes the fourth-pass numbers above for *current* status; the
earlier measurements are kept as history.

Scope: making `kept_out_of_order` answerable. A record older than the retention
window that sits above a *newer* record cannot be archived, because one anchor
covers only a contiguous prefix; retention keeps it, which is correct but was
silent. The new read-only diagnostic in `security/audit_retention.py` reports it
in eight states, and `nico health`, `jarvis doctor`, `nico audit status` and
`nico audit held-back` all read that one source.

### Measured — focused

| Command | Result |
|---|---|
| `pytest tests/security/test_audit_retention_diagnostics.py` | **27 passed** (new file) |
| `pytest tests/nico/test_health_retention.py` | **20 passed** (new file) |
| Both new files together | **47 passed** in 31.25 s |
| Seven affected files (`tests/security/{test_audit_retention,test_audit_archives,test_audit_retention_diagnostics}.py`, `tests/nico/{test_doctor_nico,test_health_cli,test_maintenance,test_health_retention}.py`) | **131 passed** in 49.97 s |
| `cargo test -p openjarvis-tools shell` | **14 passed**, 0 failed (3.91 s) |
| `cargo +1.89 clippy -p openjarvis-tools -p openjarvis-python --all-targets` | exit 0, one pre-existing `nom v1.2.4` future-incompatibility note |
| `ruff check src/ tests/` | All checks passed |
| `ruff format --check src/ tests/` | 1584 files already formatted |
| `git diff --check` | clean (only the repository's usual LF→CRLF notices) |

### Measured — regression

```
pytest tests/nico tests/security tests/channels tests/scheduler tests/tools \
       tests/cli tests/memory tests/connectors tests/install \
       -q -rs -p no:cacheprovider -m "not live and not cloud and not hub"

5895 passed, 126 skipped, 5 deselected, 0 failed, 69 warnings in 1001.67s (0:16:41)
```

| Scope | Fourth pass | Fifth pass | Difference |
|---|---|---|---|
| Nine audited suites | 5848 / 126 / 5 / 0 | **5895 / 126 / 5 / 0** | +47 passed, same skips |
| `tests/core` | 328 / 2 / 0 | **328 / 2 / 0** in 55.03 s | unchanged |
| Rust shell tests | 14 | **14** | unchanged |

The +47 is exactly the two new files (27 + 20). No skip was added, removed or
relaxed: 126 skipped + 5 deselected in the audited suites, 2 POSIX-only skips in
`tests/core`, both unchanged from the fourth pass.

### End-to-end lifecycle (Part 5)

`test_complete_retention_lifecycle` in `tests/nico/test_health_retention.py`
walks the whole scenario in one test with real pruning:

1. Three old rows, one 1-day-old row, then a backdated old row above it.
2. `prune(30)` archives and deletes exactly the three prefix rows, reports
   `kept_out_of_order: 1`, and leaves the backdated row in place.
3. `verify_chain()` is `(True, None)` and the row count is 2 — nothing lost.
4. The diagnostic reports `blocked`, 1 held-back row, range `(5, 5)`, valid chain.
5. `nico health` reports `warn` with "Retention cannot progress: 1 record(s)"
   and `jarvis doctor` reports `warn` with "held back by ordering" — the same
   verdict from the same diagnostic.
6. Two more old rows arrive; a second prune archives nothing (4 live rows stay),
   the chain still verifies, and the held-back count grows to 3 —
   `retention_view(previous_held_back=1)` therefore reports `worsening`.
7. Archived rows plus live rows equal every row ever logged (7) — no loss.
8. A prune with a window that finally passes the blocking row archives the rest:
   `deleted == 4`, the log is empty and still verifies, the diagnostic returns to
   `empty` with zero held back, every archive verifies, and health is `ok` again.

Recovery is therefore tested, not assumed.

### What this does not show

- Still no POSIX host: shell termination, POSIX lease semantics and the
  `posix_quickstart` skips are unverified here.
- The diagnostic reads local SQLite files; no network filesystem, and no test
  forces a mid-prune power cut.
- "Getting worse over repeated checks" is cycle-based (see
  `NICO_IMPLEMENTATION_PROGRESS.md`), not a persisted trend line.
- No second human reviewer.

## Sixth pass — POSIX process-tree termination (2026-11-22)

Scope: the Rust `shell_exec` backend's timeout path. Windows was executed on
this host. Linux was **compiled and linted here but not executed**: this host has
no POSIX environment (no WSL, no container, no Linux or macOS machine), and a
full cross-target build stops at `rusqlite`'s bundled SQLite build script, which
needs a Linux C toolchain.

### Root cause

`terminate_tree` spawned `Command::new("kill")` with `-KILL -<pid>` on Unix.
The group id was correct — the shell is spawned with `process_group(0)` — but the
program that was supposed to signal it came from `PATH`. On a host with a
minimal, restricted or shadowed `PATH` the group signal silently became no
signal at all, and the only remaining step was `Child::kill()`: the shell died,
its descendants survived, and the command still reported a clean timeout.
Nothing exercised that path on any runner, so the defect had no test to catch it.

A second, smaller leak was in the same function's caller: when `try_wait` itself
returned an error, the code called `child.kill(); child.wait()`, again leaving
descendants behind.

### What changed

- `terminate_tree` signals the child's process group with a direct `kill(2)`
  system call through `libc`: `SIGTERM`, a bounded 500 ms grace, then `SIGKILL`.
  No external program is consulted, so `PATH` cannot disable it.
- The group is signalled only while the direct child is unreaped. An alive or
  zombie child holds its pid, so the kernel cannot have recycled the group id
  onto an unrelated group. Ordering is deliberate: signal, then reap.
- `is_signalable_group` refuses ids 0 and 1, this process's own group and this
  process's own pid; if the guard fails, only the child is killed.
- The reap is bounded (`REAP_BUDGET`, 5 s) instead of `Child::wait()`, so an
  unkillable child cannot hang the tool.
- The `try_wait` error path now calls `terminate_tree` instead of killing the
  shell alone.
- Windows is unchanged: `taskkill /F /T /PID` still terminates the tree.

### What was executed here (Windows)

| Check | Command | Result |
|---|---|---|
| Rust shell executor tests | `cargo test -p openjarvis-tools --lib -- shell --nocapture` | **15 passed**, 0 failed, 56 filtered out (3.98 s) |
| Python `shell_exec` suite | `pytest tests/tools/test_shell_exec.py -q` | **41 passed** (20.32 s) |
| Clippy, tools crate | `cargo clippy -p openjarvis-tools --all-targets -- -D warnings` | exit 0 (only the pre-existing `nom v1.2.4` future-incompat note) |
| Formatting | `rustfmt --edition 2021 --check crates/openjarvis-tools/src/builtin/shell.rs` | exit 0 |

The 15 include the 14 pre-existing tests — normal execution, timeout of a direct
child (`ping`/`sleep`), repeated timeouts, environment isolation and passthrough,
output truncation, argument validation — plus one new cross-platform non-zero
exit test. The Windows descendant-termination test is
`command_that_exceeds_the_deadline_is_terminated_and_reported`.

### Linux compilation evidence (not execution)

The `#[cfg(unix)]` code was compiled for `x86_64-unknown-linux-gnu` here, without
running it, using a temporary scaffold that supplied `crate::traits` and a stub
`openjarvis_core` and included the real `builtin/shell.rs` through `#[path]`:

```
cargo check  --target x86_64-unknown-linux-gnu --all-targets   # exit 0
cargo clippy --target x86_64-unknown-linux-gnu --all-targets -- -D warnings  # exit 0
```

`cargo check --all-targets -v` showed a `rustc --test` invocation, so the
`posix_tests` module itself was type-checked and linted, not just the library.
The scaffold was deleted afterwards and is not part of the change. This proves
the POSIX code compiles and is lint-clean; it proves nothing about its runtime
behaviour.

### New POSIX tests (13, `#[cfg(all(test, unix))]`)

1. `a_spawned_shell_leads_its_own_process_group` — `getpgid(child) == child`, the
   child is reaped, the group is gone.
2. `this_process_and_its_group_are_never_signal_targets` — the guard refuses 0, 1,
   the test's own group and its own pid.
3. `a_timed_out_direct_child_is_terminated`.
4. `a_timed_out_tree_terminates_a_sleeping_descendant` — pid from `$!`, death
   from `/proc/<pid>/stat` and `kill(pid, 0)`.
5. `a_descendant_that_ignores_sigterm_is_force_killed` — `trap '' TERM`, death
   still happens, and elapsed time shows the grace period was not skipped.
6. `a_timed_out_tree_receives_sigterm_before_sigkill` — the descendant writes a
   marker from its own `SIGTERM` trap, proving graceful-first.
7. `a_child_that_finishes_just_before_the_deadline_is_not_timed_out`.
8. `a_child_exiting_around_the_deadline_never_hangs` — three races at exactly 1 s.
9. `repeated_timeouts_leave_no_orphans` — three rounds, then the tool still works.
10. `concurrent_runs_terminate_only_their_own_groups` — four threads, four
    distinct process groups.
11. `an_unrelated_process_is_not_signalled` — a separate `sleep` survives.
12. `a_shadowed_kill_on_path_does_not_weaken_termination` — a fake `kill` first
    on `PATH` is never run and the descendant still dies.
13. `output_past_the_limit_is_truncated_without_a_timeout`.

Synchronisation is by pid files and `SIGTERM` markers, not sleeps; every test is
bounded and cleans up its own processes.

### What is still unverified

- No POSIX signal was ever delivered on this host: **tests 1-13 have never run**.
  Their first execution is the `posix-shell` job in `.github/workflows/ci.yml`,
  which has been added but not triggered.
- `setsid` is not used, so a descendant that deliberately calls `setpgid` or
  `setsid` leaves the group and is not terminated. The tests cover inherited
  group membership only.
- macOS is untested in every sense.
- The Python fallback path (`subprocess` when the extension is absent) is
  unchanged and not covered by the POSIX tests.
## 2026-11-22 — Multi-device audit: CI workflow validation (static only)

This pass audited the repository for multi-device readiness and validated the
`posix-shell` workflow **as far as this host permits**. No test was run on Linux,
because no Linux execution environment exists on this machine.

### Environment check (Part B, first half)

| Probe | Result |
|---|---|
| `wsl.exe --list --verbose` | `The Windows Subsystem for Linux is not installed.` |
| Container runtime | `docker` not found |
| Actionlint | not installed |
| Python for parsing | `.venv` CPython 3.11.9, PyYAML 6.0.3 |

Consequence: the POSIX Rust tests were **not executed**. Nothing in this section
is a runtime result for them.

### Method

`yaml.safe_load` parsed `.github/workflows/ci.yml` successfully, then a script
walked every job and step asserting structural invariants. `actionlint` was not
available and was not downloaded (that would be a network install outside the
task's scope), so this is a **syntax and structure** check, not a semantic
GitHub Actions check.

### Workflow under validation

`name: CI`, triggers `push`/`pull_request` on `main`, `concurrency` per ref,
`permissions: contents: read`. Six jobs: `security` (reusable
`security-sast.yml`), `lint`, `test` (Ubuntu, Python 3.11/3.12 matrix),
`test-windows`, `rust`, and the new `posix-shell`.

The `posix-shell` job, all steps with `working-directory: rust`:

| Step | Command / action | Validated |
|---|---|---|
| Checkout | `actions/checkout@v7` | pinned tag |
| Toolchain | `rustup show active-toolchain` then `rustup component add clippy rustfmt` | reads the pin instead of restating it |
| Native deps | `apt-get update`, `apt-get install -y --no-install-recommends build-essential pkg-config` | non-interactive, `--no-install-recommends` |
| Cache | `actions/cache@v6`, key includes `hashFiles('rust/Cargo.lock')` | pinned, lock-keyed |
| Build | `cargo build -p openjarvis-tools --locked` | `--locked` present |
| Tests | `cargo test -p openjarvis-tools --lib --locked -- builtin::shell --nocapture` | filter matches the module path; lib only |
| Clippy | `cargo clippy -p openjarvis-tools --all-targets --locked -- -D warnings` | `--all-targets` compiles the `#[cfg(all(test, unix))]` module; warnings denied |
| Formatting | `rustfmt --edition 2021 --check crates/openjarvis-tools/src/builtin/shell.rs` | path correct relative to `rust` |

### Results

| Check | Result |
|---|---|
| YAML parses | PASS |
| Every job has `runs-on` and a `steps` list | PASS (6/6) |
| Every step is exactly one of `run` or `uses` | PASS |
| Every `uses` carries an `@ref` | PASS |
| `posix-shell` working directory consistent with every path | PASS (`rust`) |
| Toolchain read from `rust/rust-toolchain.toml` (`channel = "1.89"`, `rustfmt`+`clippy`) | PASS |
| Build, test and clippy all use `--locked` | PASS (3/3 cargo invocations; `rustfmt` needs none) |
| Test filter selects the POSIX module | PASS |
| `-D warnings` present | PASS |
| `rustfmt --check` targets the touched file only | PASS |
| No `workflow_dispatch`, no `git push`, no `${{ }}` inside `run:` blocks | PASS |
| **Runtime execution on Linux** | **NOT RUN — no Linux environment** |

### Limitations of this validation, stated plainly

1. **PyYAML is a YAML 1.1 parser.** It coerces the `on:` key to boolean `True`
   (observed: top-level keys parsed as `name`, `on(coerced-to-True)`,
   `concurrency`, `permissions`, `jobs`). Any tool that relies on this parse to
   find the triggers will see no trigger at all. GitHub's own parser is 1.2 plus
   its own schema; this check cannot validate the `on:` block's semantics.
2. It cannot validate action input schemas (`checkout@v7` inputs, cache keys),
   expression contexts (`secrets`, `matrix`, `needs`), runner image contents, or
   default shell behaviour.
3. It cannot prove `rustup show active-toolchain` succeeds on a cold runner, that
   `rust-toolchain.toml` is honored, or that `build-essential` is sufficient for
   `rusqlite`'s bundled SQLite. Those are runtime facts.
4. The `posix-shell` job has **never been triggered**. It is committed on a
   feature branch; `ci.yml` triggers only on `main`, and nothing was pushed.

### What this does and does not establish

- **Establishes:** the workflow is well-formed YAML, has a valid job/step
  structure, pins its toolchain through the repository file, installs the native
  dependencies a bundled-SQLite build needs, runs the POSIX module only, denies
  clippy warnings, and format-checks exactly the file this work touched.
- **Does not establish:** that it passes. Whether the 13 POSIX tests pass on
  Linux remains **pending**, and the P0 item stays open until the job runs on a
  Linux runner.
- Unchanged by this pass: Windows evidence (15 `builtin::shell` Rust tests, 71
  `openjarvis-tools` tests, 41 Python `shell_exec` tests) and the
  `x86_64-unknown-linux-gnu` compile/lint evidence recorded in the sixth pass.

## 2026-11-22 — P0-1 implementation: per-device enrollment tokens

Windows host, `.venv` CPython 3.11.9, `pytest -p no:cacheprovider`. This pass
implements and tests the enrollment change described in §23 of
`docs/NICO_ARCHITECTURE.md`; it re-runs nothing from the CI validation above.

### What ran

| Command | Result |
|---|---|
| `pytest tests/nico/test_remote.py tests/nico/test_mobile.py -m "not live and not cloud and not hub"` | **167 passed, 2 skipped, 0 failed** (34 s) |
| `pytest tests/nico tests/security tests/channels tests/scheduler tests/tools tests/cli tests/memory tests/connectors tests/install -m "not live and not cloud and not hub"` | **5917 passed, 126 skipped, 5 deselected, 0 failed** (766 s) |
| `pytest tests/server` | **503 passed** (105 s) |
| `pytest tests/core tests/server` (one process) | 826 passed, 2 skipped, **5 failed** — see the isolation note |
| `ruff check` on the 4 changed Python files | clean |
| `ruff format --check` on the 4 changed Python files | 4 files already formatted |
| `node --check` on the served `/m/app.js` and `/m/sw.js` | exit 0 for both |

The 2 skips in the focused run are the pre-existing `POSIX file modes` tests
(`test_remote.py:259`, `test_mobile.py:274`), which cannot run on Windows; the
`0600` guarantees on `nico_devices.db` and `nico_pairing.json` therefore remain
unverified by tests on this host, as before.

### New coverage

`TestDeviceEnrollment` in `tests/nico/test_remote.py` adds **22** integration
tests driving the real HTTP server and a real `DeviceRegistry` on a temporary
database: issuance, token ≠ code, distinct tokens per device, independent
registration, per-device authentication, a spoofed device-identity header,
chat with a device token, unauthenticated denial, owner-key separation,
revocation isolation, re-enrollment after revocation, survival of a backend
restart, list/error/storage leakage, invalid code, cross-origin enrollment,
label derivation and validation, client storage, and CLI compatibility.

`tests/nico/test_mobile.py` re-points the web suite at device tokens: the
pairing code is asserted to be rejected on data routes, `X-NICO-Pairing` is
asserted to be ignored, and the pair endpoint is asserted to return a token and
no code.

### Defect found and fixed in this pass (pre-existing)

The served client script did not parse. `openStatus` built its integrations
string with `}.join('\n')` written with a single backslash inside the Python
literal, so the served `app.js` contained a **raw newline inside a JS string
literal**. `node --check` on the script extracted from `HEAD` fails with
`SyntaxError: Invalid or unexpected token` at the same point, so this predates
the enrollment change; because the whole client is one IIFE, the app's script
could not have run at all. Fixed by escaping the backslash, and guarded by
`TestMobileWeb::test_app_script_escapes_the_newlines_it_joins`. Both `_JS` and
`_SW` now pass `node --check`. No test in the repository previously parsed the
served script, which is why this was invisible.

### Isolation note (not caused by this change)

Running `tests/core` and `tests/server` in one process reports 5 failures
(`test_api_routes.py::TestAgentRoutes::{test_list_agents,test_create_agent}`,
both `test_deep_research_tools_wiring` cases, and
`test_security_factory_wiring::test_factory_synchronizes_prebuilt_rlm_lazy_executor_runtime`).
They pass when `tests/server` or the affected files are run on their own
(503 passed), and nothing in `tests/server` or `src/openjarvis/server` imports
`nico.mobile` or `nico.mobile_web` — the mobile change cannot reach them. They
are recorded here as a pre-existing cross-suite isolation defect, not as a pass
and not as a regression from this task.

### Not tested in this pass

- No browser or device drove `/m/`: the client change (localStorage key,
enrollment exchange, disconnect button) is verified by `node --check`, by
  assertions on the served asset text, and by the server contract — not by a
  real page load. Refresh, reconnect and revoke-then-enroll behaviour was proven
  at the HTTP level only.
- `frontend/` was not rebuilt: `frontend/node_modules` is absent in this
  workspace and no file under `frontend/` changed. The React PWA still uses the
  owner `OPENJARVIS_API_KEY` and was not part of this change.
- WebSocket device authentication was not tested because it does not exist: the
  phone app polls HTTP and `/v1/ws` remains owner-key only.
- Token expiry, renewal and device identity in `SecurityEvent` audit rows are
  unimplemented (P0-2, P0-3), so there is nothing to test.
- The pairing-code lockout was exercised indirectly (an invalid code issues no
  token) but the 8-attempt lockout path itself was not re-driven over HTTP in
  this pass; the existing `PairingStore` lockout tests still pass.

## 2026-11-22 (second pass) — P0-2 credential lifetime, renewal and browser verification

Windows host, `.venv` CPython 3.11.9, `pytest -p no:cacheprovider`. This pass
implements P0-2 (device-token expiry, pairing-code expiry, explicit renewal,
client handling, migration) and, unlike the P0-1 pass, drives the served `/m/`
application in a real browser. It is **uncommitted**: only the P0-1 commit
`5eb13e3` is in git history at the time of writing.

### What ran

| Command | Result |
|---|---|
| `pytest tests/nico/test_remote.py tests/nico/test_mobile.py -m "not live and not cloud and not hub"` | **214 passed, 2 skipped, 0 failed** (59 s) |
| `pytest tests/nico tests/security tests/channels tests/scheduler tests/tools tests/cli tests/memory tests/connectors tests/install -m "not live and not cloud and not hub"` | **5963 passed, 126 skipped, 5 deselected, 0 failed** (789 s) |
| `pytest tests/server` | **503 passed, 0 failed** (98 s) |
| `ruff check` on the 8 changed Python files | clean |
| `ruff format` / `ruff format --check` on the same files | formatted / clean |
| `node --check` on the served `/m/app.js` and `/m/sw.js` | exit 0 for both |
| `pytest tests/cli` | **828 passed, 4 skipped, 0 failed** (112 s) |
| Browser pass (see below) | **22/22 checks passed** |

One consistency edit — `DeviceRegistry.count` no longer counts revoked or expired rows
as "active", with `test_expired_devices_are_not_counted_as_active` — landed after
the broad run. `tests/nico` (214 passed) and `tests/cli` (828 passed) were re-run
after it; the 13-minute broad run below predates that single edit and does not
cover it.

The 2 skips are the pre-existing POSIX `0600` tests, which cannot run on
Windows; the file-mode guarantees on `nico_devices.db` and `nico_pairing.json`
remain unverified by tests on this host.

The pre-existing `tests/core` + `tests/server` single-process ordering defect
recorded in the P0-1 entry above was **not** re-run in this pass. `tests/server`
on its own is green (503 passed), and nothing in this change touches that code.

### Browser verification of `/m/`

Tooling already present in the workspace, nothing installed: Playwright **1.65.1**
(Python) with the bundled `chromium-1254`, launched headless by
`playwright.sync_api`. The server was the real `create_mobile_server` path bound
to **127.0.0.1** on an ephemeral port, with `OPENJARVIS_HOME`/`OPENJARVIS_CONFIG`
pointing at a throwaway directory, the pairing code generated by the real
`python -m openjarvis.cli mobile pair`, and revocation performed by the real
`python -m openjarvis.cli remote devices revoke <id>`. Chat answers were injected
so no model was loaded. A second server with a 15-second device lifetime was
used only to watch a token age out. The harness directory was deleted afterwards.

Checks that passed (each asserted, not eyeballed):

1. `/m/` renders, title `NICO`, composer present, **no uncaught JS exception**.
2. Enrollment sheet appears when no token is stored (heading "Enroll this device").
3. Enrolling with the pairing code returns `status: paired`, a `nico_…` token, a
   stable `device_id` and an `expires_at`.
4. The token is stored under `localStorage['nico.device-token']` (37 chars); the
   value was never printed.
5. After enrollment the pairing code is absent from `localStorage`, the legacy
   `nico.pairing` key is gone, and the code is not in the URL.
6. The Status sheet shows `Windows PC · <device_id>` and `expires <timestamp>` —
   this check **failed** against the committed P0-1 code (see defects below).
7. A page reload keeps the device authenticated (no re-enrollment, history loads).
8. Approvals, New (clears the conversation) and Status all work.
9. "Disconnect this device" clears the token and returns to enrollment.
10. Revoking a device through the CLI makes that token `401 bad-device`, and the
    app returns to enrollment on reload.
11. A second, independently enrolled browser context stays authenticated while
    the first device is revoked.
12. No uncaught exceptions, no failed requests (navigation-aborted requests
    excluded explicitly), no unexpected console errors. Nine 401 "Failed to load
    resource" notices are the expected authentication refusals.
13. No token or pairing code appears in any URL, in the server log (7 KB, DEBUG),
    or in any error body — checked against four distinct tokens plus the code.
14. "Renew this device token" returns 200, rotates the stored value, leaves the
    device working and makes the previous token `401 bad-device`.
15. After the short lifetime elapses the app clears the token, returns to the
    enrollment sheet with "This device token expired…", and the server answers
    the old token with `401 expired-device` (distinct from revoked).

### Defects the browser pass found (both pre-existing in the P0-1 commit)

1. **Device identity never reached the UI.** The Status sheet reads
   `device_id`/`device_label` from `GET /v1/mobile/dashboard`, but
   `dashboard.snapshot()` knows nothing about the caller and the route returned
   the generic snapshot. The Device card therefore showed "this device" with no
   id, so P0-1's "per-device identity in mobile status" was true of the JSON API
   only. The mobile route now adds `device_id`, `device_label` and
   `device_expires_at` to the snapshot; guarded by
   `test_dashboard_includes_the_device_identity` and
   `test_dashboard_reports_the_calling_device`.
2. **The enrollment sheet could be hidden behind the Status sheet.** When a
   request failed authentication while Status was open, the pairing sheet was
   shown underneath the still-open Status sheet. `showPairing` now closes the
   Status and Approvals sheets first.

Neither defect was visible to `node --check` or to the HTTP-contract tests, which
is why the browser pass was worth running.

### Still not tested

- No physical phone, no iOS/Android browser, no installed PWA (standalone mode).
- No HTTPS/TLS run: the harness used plain HTTP on loopback only. The TLS path
  (`nico.tls`) was not exercised.
- `frontend/` was not rebuilt and not loaded; the React PWA still uses the owner
  `OPENJARVIS_API_KEY` and is not part of this change.
- POSIX `0600` file modes (2 skipped tests, as before).
- Real clock behaviour over 30 days: expiry was proven with injected clocks and a
  15-second lifetime, not by waiting.
- Device identity in `SecurityEvent` audit rows, and an audit row for renewal:
  unimplemented (P0-3), so there is nothing to test.
- The `tests/core` + `tests/server` combined-process ordering defect was not
  re-run in this pass.

## 2026-11-22 — P0-1 UI correction committed, P0-2 reviewed, P0-3 implemented

Branch `feature/nico-complete-remediation`. Only the P0-1 UI correction was
committed (`93379fc`); P0-2 and P0-3 remain in the working tree.

### Committed this pass

`93379fc fix(nico): correct mobile device status and enrollment UI` — one file,
15 insertions, 1 deletion, isolated from the P0-2 work in the same file by
staging a reconstructed blob (the worktree was never reverted). Verified
`git show HEAD:src/openjarvis/nico/mobile_web.py | grep -cE
'expires_at|renew|use_actor|mobile_actor'` → `0`.

### P0-2 review

One defect was confirmed and fixed: a request already in flight with a token
that a renewal had just superseded received `401 bad-device`, and the client
then erased the *new, valid* token and demanded re-enrollment. The client now
retries once with the stored token when it differs from the one the request
presented, and only clears the token when the current one is refused. Regression
test: `test_client_retries_a_rotated_token_instead_of_forgetting_it`.

Everything else in the review held: atomic single-`UPDATE` rotation pinned to
the presented digest, stable device identity, expired/revoked cannot renew, a
failed renewal writes nothing, digest-only storage, no token in logs, URLs,
listings or errors, expiry-aware counts and a fail-closed migration.

### New P0-3 tests

- `tests/security/test_actor.py` — 34 tests: actor model and subject namespacing,
  context set/reset on success and exception, eight concurrent threads and five
  async tasks, background inheritance and explicit continuation, gateway
  resolution (owner, agent, device, missing identity, explicit assignment),
  spoofed payload identity, approval attribution, audit identity, versioned
  chain hash, tampering detection, idempotent migration, legacy rows and legacy
  archives, and a real prune whose archive keeps actor identity and verifies.
- `tests/nico/test_mobile.py` — 8 tests: dashboard identity from the token
  (with a spoofed header and query), two devices reporting their own identity
  concurrently, no actor on an unauthenticated request, renewal and enrollment
  audited without token or pairing code, WhatsApp identity only after the
  allow-list, and the WhatsApp decision attributed to the contact.

### Commands and results

All runs used `-p no:cacheprovider -m "not live and not cloud and not hub"` and
a temporary `OPENJARVIS_HOME` from `tests/conftest.py`.

| Command | Result | Exit |
|---|---|---|
| focused: `test_actor`, `test_mobile`, `test_remote`, `test_rbac`, `test_maintenance`, `test_audit`, `test_merkle_audit`, `test_audit_archives`, `test_audit_retention`, `test_audit_retention_diagnostics` | 372 passed, 2 skipped (104 s) | 0 |
| `tests/nico` | 1258 passed, 4 skipped, **1 failed** (unrelated, below) | 1 |
| `tests/security` | 960 passed, 37 skipped, **5 failed** (unrelated, below) | 1 |
| `tests/channels` | 904 passed, 2 skipped | 0 |
| `tests/server` | 503 passed | 0 |
| `tests/cli` | 828 passed, 4 skipped | 0 |
| `tests/scheduler tests/tools tests/memory tests/connectors tests/install` | 2073 passed, 79 skipped, 5 deselected | 0 |
| `tests/core` (separate process) | 328 passed, 2 skipped | 0 |
| `tests/security/test_audit_prune_deterministic.py` + `test_audit_prune_multiprocess.py` | 10 passed | 0 |
| `ruff check` on all changed Python files | all checks passed | 0 |
| `ruff format --check` on the same files | 13 already formatted | 0 |
| `node --check` on the served `app.js` and `sw.js` | both parse | 0 |

Three test helpers duplicated the audit hash formula
(`test_audit_prune_deterministic`, `test_audit_prune_multiprocess`,
`test_audit_orphan_cleanup`). They now call the production
`row_chain_hash`/`chain_fields`, which is what makes them verify actor identity
and a row's own hash version instead of assuming one grammar.

### Failures not caused by this work

Six tests fail because a **concurrent, unrelated workstream in the same working
tree** registers a `desktop_elements` tool without a capability declaration:
`tests/security/test_capabilities.py` (2),
`tests/security/test_tool_inventory.py` (3) and
`tests/nico/test_doctor_nico.py::test_tool_security_checks_pass` (1). The
message is always `Missing: desktop_elements`. That workstream's files
(`src/openjarvis/tools/desktop.py`, `src/openjarvis/cli/desktop_cmd.py`,
`pyproject.toml`, `src/openjarvis/nico/uia.py`, `uia_probe.ps1`,
`tests/nico/test_uia.py`, four `docs/NICO_DESKTOP_*` files) were never staged,
committed or modified by this pass.

### Browser

Not repeated in this pass. The P0-1 UI correction had already been verified in a
real browser (Playwright, 22/22 checks) in the previous pass; the only client
change since then is the renewal retry, which is asserted against the served
source and parses under `node --check`. It has not been exercised in a browser.

### Still not tested

- HTTPS/TLS, a physical phone, an installed PWA, and the `frontend/` React build.
- Simultaneous renewals driven from two real browser tabs (the server side is
  covered by `test_a_lost_renewal_race_changes_nothing`; the client retry is
  asserted structurally).
- Expiry refusal as an audit event: no such event is written, by design gap.
- POSIX `0600` modes (2 skipped, as before).
