# NICO Rust Memory Backend (`openjarvis_rust`)

Date: 2026-11-21 (created) · **2026-11-22 (built, verified, BM25 surface closed)**
Status on this host: **built from source, installed into `.venv`, imported and
exercised by the test suite.** Latest measurement (2026-11-22, after the Rust
`shell_exec` parity pass): `tests/memory` **260 passed, 9 skipped**; the nine
audited suites **5810 passed, 126 skipped, 5 deselected, 0 failed**.
**No remaining skip names `openjarvis_rust`** — measured, the string does not
appear once in the `-rs` skip summary of that run, and no skip names
`shell_exec` either.

The earlier same-day measurement after the BM25 binding and Windows-permission
pass — 5779 passed / 129 skipped, with four open Rust `shell_exec` gaps — is kept
below as history; the shell section records what closed them.

The 186 Rust-path skips recorded below (2026-11-21) are all resolved. The last
four were a genuine **binding** gap rather than a missing build: the Rust PyO3
class `BM25Memory` exposed `store`/`retrieve`/`count` but not `delete()`/`clear()`,
even though the core crate implemented both. Those two methods were added on
2026-11-22 (section below). The intermediate measurement of the same day — 236
passed / 14 skipped in `tests/memory`, 5755 / 134 across the nine suites — is
kept below as history: it was taken *before* those bindings existed.

This is **not** NICO activation. The extension is a memory backend installed in
the local `.venv`; NICO itself remains uninstalled and inactive.

### Historical status (2026-11-21, superseded)

Not built — no `cargo` and no `rustc` were installed. `tests/memory` then reported
179 passed / 71 skipped, 61 of them this extension (57 naming `openjarvis_rust`,
including the BM25 import failures, plus 4 BM25 `delete()`/`clear()` surface skips)
and 10 optional backends; across the nine audited suites 186 skips were Rust-path.
Those figures are kept as the pre-build baseline, not as current results.

## What the extension is

| Item | Value |
|---|---|
| Crate package | `openjarvis-python` (`rust/crates/openjarvis-python/Cargo.toml`) |
| Import name | `openjarvis_rust` (`[lib] name`, `crate-type = ["cdylib"]`) |
| Binding | PyO3 `0.29`, `extension-module` feature |
| Rust edition | 2021 |
| Workspace | 17 crates; `openjarvis-python` depends on all of them |
| Workspace resolver | 2 |

## Toolchain requirements (measured from the tree)

| Requirement | Value | Source |
|---|---|---|
| Rust | **1.89** (pinned) | `rust/rust-toolchain.toml` (`channel = "1.89"`, components `rustfmt`, `clippy`) |
| Minimum Rust | 1.89 | `rust/Cargo.toml` `[workspace.package] rust-version`; `uuid` 1.27 requires it |
| Python | `>=3.11,<3.14` | `pyproject.toml` `requires-python` |
| Local interpreter | 3.11.9 in `.venv` | supported |
| maturin | `>=1.12.6`; **1.16.0 is installed** in the venv | `pyproject.toml` dev extra |
| C toolchain (Windows) | MSVC C++ build tools (linker) | required by PyO3 on Windows |
| Native libs | none beyond the bundled `rusqlite` feature | workspace dependencies |

## Windows build (reproducible)

```powershell
# 1. Rust toolchain (rustup also installs cargo)
winget install --id Rustlang.Rustup -e
rustup toolchain install 1.89
rustup default 1.89

# 2. MSVC C++ build tools (if not already present)
winget install --id Microsoft.VisualStudio.2022.BuildTools -e `
  --override "--quiet --add Microsoft.VisualStudio.Workload.VCTools --includeRecommended"

# 3. Build into the existing virtual environment (from the repository root)
.\.venv\Scripts\python.exe -m maturin develop `
  --manifest-path rust/crates/openjarvis-python/Cargo.toml

# 4. Verify the import and the memory tests
.\.venv\Scripts\python.exe -c "import openjarvis_rust; print('openjarvis_rust OK')"
.\.venv\Scripts\python.exe -m pytest tests/memory -q
```

If `uv` is preferred, the equivalent is:

```
uv run maturin develop -m rust/crates/openjarvis-python/Cargo.toml
```

The `develop` target installs the wheel into the active environment; run it with
the `.venv` interpreter (or through `uv run`) so the extension lands where the
tests import it.

## Verification checklist

1. `python -c "import openjarvis_rust"` succeeds.
2. `python -c "import openjarvis_rust as m; print([n for n in dir(m) if not n.startswith('_')][:10])"` lists the memory API.
3. `pytest tests/memory -q` loses the Rust-related skips; measured 2026-11-22, after
   the BM25 bindings, it reports **260 passed / 9 skipped** — all nine skips are
   optional third-party backends, with no import failures and no BM25 skip.
4. `pytest tests/cli/test_ask_context.py -q` no longer skips its memory-backed cases.

## CI support (already present)

| Workflow | Job | What it does |
|---|---|---|
| `.github/workflows/ci.yml` | `test` (Ubuntu, Python 3.11/3.12) | installs `dtolnay/rust-toolchain@stable`, caches `rust/target`, runs `maturin develop` before pytest |
| `.github/workflows/ci.yml` | `test-windows` (Windows, Python 3.12/3.13) | installs Rust and runs `maturin develop --manifest-path rust/crates/openjarvis-python/Cargo.toml`, then imports the module |
| `.github/workflows/ci.yml` | `rust` | workspace `cargo` checks on Ubuntu |
| `.github/workflows/desktop.yml` | desktop build | installs Node 22 and builds the Tauri frontend (separate from this extension) |

`dtolnay/rust-toolchain@stable` currently installs a newer stable release than
1.89; the workspace's `rust-toolchain.toml` pins 1.89 for local `rustup` use, and
the code is expected to build on both. No CI workflow pins an older toolchain
that would fail the 1.89 minimum.

## Build on this host — measured 2026-11-22

| Step | Result |
|---|---|
| Prebuilt-wheel search | **no usable wheel** — the GitHub repository publishes no releases (API `releases` → `[]`); PyPI `OpenJarvis` 1.0.4 ships only `py3-none-any` wheels with no native module (0 platform/ABI-tagged files across 270 releases); no `.whl` in the tree; CI builds the extension but publishes no artifact |
| Install route | official `winget install --id Rustlang.Rustup -e` (rustup 1.29.3), then `rustup toolchain install 1.89 --profile default --component rustfmt --component clippy`; MSVC from the official `https://aka.ms/vs/17/release/vs_BuildTools.exe` bootstrapper with `--add Microsoft.VisualStudio.Workload.VCTools --includeRecommended` (elevation approved by the owner) |
| Rust | rustc 1.89.0 (29483883e 2025-08-04), cargo 1.89.0 (c24e10642 2025-06-23); `rust/rust-toolchain.toml` selects 1.89 by override, the global default (`stable`) was left unchanged |
| MSVC | VS 2022 Build Tools at `C:\Program Files (x86)\Microsoft Visual Studio\2022\BuildTools`; `cl` 19.44.35230 for x64 (toolset 14.44.35207); VS CMake available |
| Windows SDK | 10.0.26100.0 |
| Shell | `VsDevCmd.bat -arch=amd64 -host_arch=amd64` — `cl.exe` is not on a plain PATH |
| Build command | `.\\.venv\\Scripts\\maturin.exe develop --manifest-path rust/crates/openjarvis-python/Cargo.toml` (dev profile) |
| Result | `Finished dev profile [unoptimized + debuginfo] target(s) in 6m 20s`; wheel `openjarvis_rust-0.1.0-cp311-cp311-win_amd64.whl`; `Installed openjarvis-rust-0.1.0` (editable) |
| Artifact | `.venv\Lib\site-packages\openjarvis_rust\openjarvis_rust.cp311-win_amd64.pyd` (27.1 MB, debug build with matching `.pdb`) |
| Import | `find_spec("openjarvis_rust")` → `.venv\Lib\site-packages\openjarvis_rust\__init__.py` (editable shim); `import openjarvis_rust` succeeds; 89 exported names; `openjarvis._rust_bridge.RUST_AVAILABLE` is `True` |
| Smoke test | `BM25Memory().store/retrieve/count` returns a scored hit; `SQLiteMemory(":memory:")` store/delete/count round-trips; malformed metadata raises `ValueError` |
| Memory suite | **236 passed, 14 skipped** (before the BM25 bindings) |
| Nine audited suites | **5755 passed, 134 skipped, 5 deselected, 0 failed** in 759.95 s (before the BM25 bindings) |
| Rebuild after the BM25 bindings | `Finished dev profile [unoptimized + debuginfo] target(s) in 26.77 s`; `openjarvis_rust.cp311-win_amd64.pyd` replaced, 27,103,744 B (was 27,099,648 B) |
| Memory suite (after the BM25 bindings) | **260 passed, 9 skipped** in 8.69 s |
| Nine audited suites (after the BM25 bindings) | **5779 passed, 129 skipped, 5 deselected, 0 failed** in 829.86 s |
| `tests/core` (after the Windows permission fix) | **328 passed, 2 skipped, 0 failed** in 26.24 s |

The build used the existing `.venv` interpreter and changed no dependency version
(`Cargo.lock` and `pyproject.toml` untouched).

## BM25 `delete()`/`clear()` PyO3 surface — closed 2026-11-22

| Item | Value |
|---|---|
| Binding file | `rust/crates/openjarvis-python/src/storage.rs` — `PyBM25Memory` |
| Core implementation | `rust/crates/openjarvis-tools/src/storage/bm25.rs` — `MemoryBackend::delete` / `MemoryBackend::clear`, **unchanged** |
| Added methods | `delete(doc_id: &str) -> PyResult<bool>`, `clear() -> PyResult<()>` — same delegation and `OpenJarvisError` → `RuntimeError` mapping as the SQLite, FAISS and ColBERT bindings |
| Semantics | `delete` → `True` when the id existed, `False` when it did not (including an already-deleted id); `clear` empties the document vector, so term statistics and the document-frequency table are rebuilt from whatever is stored afterwards |
| Thread safety | the core `RwLock<Vec<Document>>` is untouched: `delete`/`clear` take the write lock, reads keep the read lock |
| Python wrapper | unchanged — `openjarvis/tools/storage/bm25.py` already delegated `delete()`/`clear()` to the Rust object, which is why the gap only ever surfaced at the binding |
| Algorithm | untouched — no scoring change, no new dependency, no `Cargo.lock` change |
| API proof | `dir(openjarvis_rust.BM25Memory())` → `backend_id, clear, count, delete, retrieve, store`; store → `delete` `True` → `delete` again `False` → `delete` unknown `False` → `clear` → `count` `0` → store after clear returns a fresh UUID and is retrievable |
| Rust tests | `cargo test -p openjarvis-tools bm25` → **7 passed, 0 failed** (2 pre-existing + 5 new for delete/clear semantics) |
| Python tests | `tests/memory/test_bm25.py` (20 tests) and the `[bm25]`/`[hybrid]` delete/clear parametrizations in `tests/memory/test_storage_suite.py` run instead of skipping |
| Formatting / lint | `cargo clippy -p openjarvis-tools -p openjarvis-python --all-targets` → exit 0, no new warning |

`tests/memory/test_bm25.py` carried a module-level `importorskip("rank_bm25")` left
over from the removed Python fallback. With `rank_bm25` absent it skipped the whole
module, hiding 12 pre-existing BM25 tests; it was removed because the backend no
longer imports that library. No other skip condition was touched.

## Rust `shell_exec` — execution parity closed 2026-11-22

The Rust shell tool was the *primary* backend while being the least complete: it
called `Command::output()`, which blocks until the child exits, inherits the whole
parent environment and buffers unlimited output. The Python wrapper owned the
security contract but only ever passed `(command, cwd)` across the boundary, so
timeout, isolation, `env_passthrough` and truncation applied to the fallback path
only.

| Aspect | Before | After |
|---|---|---|
| Timeout | none — `Command::output()` waited forever | 1–300 s (default 30, clamped in both layers); the child is spawned, polled and terminated at the deadline; `taskkill /F /T /PID` on Windows, `kill -KILL -<pgid>` on POSIX after `process_group(0)`, then `wait()` reaps it |
| Environment | the daemon's entire environment, including API keys | `env_clear()` plus the same allowlist the Python fallback uses (`PATH`, `HOME`, `USER`, `LANG`, `TERM`, and on Windows `SystemRoot`, `SystemDrive`, `COMSPEC`, `PATHEXT`, `TEMP`, `TMP`, `USERPROFILE`, `LOCALAPPDATA`, `APPDATA`) |
| `env_passthrough` | ignored | names validated (`[A-Za-z_][A-Za-z0-9_]*`), values copied from the parent only, so a caller can select a variable but never inject one; a rejected entry is reported by index and its text is not echoed |
| Output | unbounded `Vec<u8>` per stream | 102,400 bytes per stream, drained past the limit so a chatty child never blocks on a full pipe; both pipes read on separate threads, so simultaneous stdout/stderr cannot deadlock |
| Truncation marker | n/a | `... (stdout truncated)` / `... (stderr truncated)` in the content plus structured flags |
| Exit status | Python forced `success=True`, `returncode=0` for every Rust reply | the PyO3 method returns a dict (`content`, `stdout`, `stderr`, `returncode`, `timed_out`, `truncated`, `timeout_seconds`); the wrapper reports `success = returncode == 0 and not timed_out` |
| Quoted commands | mangled on Windows — std re-quoted the whole argument before `cmd /C` | `raw_arg` passes the command verbatim, matching `subprocess(shell=True)` |

Security posture is unchanged: authorization, risk classification, approval,
command validation and audit still run in Python before the backend is reached;
the Rust change adds no path around the gateway and no new dependency.

| Evidence | Result |
|---|---|
| `cargo test -p openjarvis-tools shell` | **14 passed, 0 failed** — timeout bound and elapsed-time ceiling, repeated timeouts, parent-env isolation, passthrough allow/deny, invalid names, `read_capped` below/at/above the limit, UTF-8 boundary trimming |
| `tests/tools/test_shell_exec.py` | **40 passed, 0 skipped** (was 22 passed / 4 skipped) |
| `cargo clippy -p openjarvis-tools -p openjarvis-python --all-targets` | exit 0, no new warning |
| `rustfmt --check` on both modified files | clean |

## Remaining gaps (measured 2026-11-22)

| Item | Detail |
|---|---|
| BM25 `delete()`/`clear()` | **Closed 2026-11-22** — both are exposed by `PyBM25Memory` and covered by Rust and Python tests; the 4 `tests/memory/test_storage_suite.py` skips are gone. |
| Optional backends | 9 skips in `tests/memory` for `faiss`, `colbert-ai` and `sentence-transformers` — unrelated to Rust. (`rank_bm25` is no longer relevant: BM25 runs in Rust.) |
| Rust `shell_exec` surfaces | **Closed 2026-11-22** — the Rust shell tool now enforces a bounded timeout that terminates the process tree, replaces the inherited environment with an allowlist, honours `env_passthrough` and truncates each output stream; the exit status crosses the boundary as structured data. The 4 skips in `tests/tools/test_shell_exec.py` are gone and 40 tests pass. See the shell section below. |
| Platform skips | Symlink and POSIX-only installer/permission tests still skip on Windows; none mentions `openjarvis_rust`. |
| Activation | The extension lives in the local `.venv` only. NICO is still **not installed and not activated**. |

## Why it was blocked before (2026-11-21, historical)

- `command -v cargo` → not found.
- `command -v rustc` → not found.
- `rust/target` was absent (nothing had been compiled).
- `maturin 1.16.0` was installed, so only the Rust toolchain and MSVC were missing.

## POSIX verification status (2026-11-22, fourth pass)

The timeout/termination path has a POSIX branch, and it is **not verified**:

- `#[cfg(unix)] cmd.process_group(0)` puts the shell in its own process group.
- `terminate_tree` sends `kill -KILL -<pgid>` to that group, then calls
  `child.kill()` and `child.wait()` as a backstop for a shell that ignored it.

What this Windows host can and cannot do:

| Step | Result |
|---|---|
| WSL2 Ubuntu | not installed (`wsl.exe --list --verbose` → "The Windows Subsystem for Linux is not installed") |
| Docker or any Linux container | not available (`command -v docker` → nothing) |
| macOS | not available |
| Rust std for `x86_64-unknown-linux-gnu` | installed for toolchains 1.89 and stable |
| `cargo +1.89 check -p openjarvis-tools --all-targets --target x86_64-unknown-linux-gnu` | **blocked** at `rusqlite`'s bundled SQLite build script: `failed to find tool "x86_64-linux-gnu-gcc"` |

So the POSIX branch has never been compiled, let alone executed, by this change
or on this machine. It was reviewed line by line instead (see F4 below). No
claim of POSIX support is made anywhere in these documents.

### What must be run on a POSIX host

```bash
cargo test -p openjarvis-tools shell           # expect 14 passed, 0 failed
maturin develop --manifest-path rust/crates/openjarvis-python/Cargo.toml
python -c "from openjarvis._rust_bridge import RUST_AVAILABLE; print(RUST_AVAILABLE)"
pytest tests/tools/test_shell_exec.py -q -rs   # expect 41 passed, 0 skipped
```

`tests/tools/test_shell_exec.py::test_a_timed_out_command_cannot_leave_a_descendant_running`
is the decisive test. It passes on Windows today (the descendant is killed by
`taskkill /F /T`), and it is written portably — a child takes an OS lock, writes
a "started" marker, then writes a "survived" marker only if it outlives the
timeout — but its POSIX branch has not run.

### Finding from the review of the unix branch

| ID | Severity | Finding |
|---|---|---|
| F4 | Low | `terminate_tree` spawns the external `kill` binary by name, using the daemon's `PATH`. A POSIX host or hardened service environment without `/bin/kill` or `/usr/bin/kill` on `PATH` falls through to `child.kill()`, which kills only the shell and leaves its descendants running. Not changed in this pass on purpose: the branch cannot be compiled here, so an edit would be unverified code, not a fix. Recommended fix alongside the first POSIX CI run: try `/bin/kill`, then `/usr/bin/kill`, then `kill`, and treat a non-zero exit as a failure to signal the group. |
