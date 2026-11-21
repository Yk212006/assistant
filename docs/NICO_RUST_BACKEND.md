# NICO Rust Memory Backend (`openjarvis_rust`)

Date: 2026-11-21
Status on this host: **not built** — no `cargo` and no `rustc` are installed.
`tests/memory` currently reports **179 passed, 71 skipped**, and every skip names
this extension.

This document records the exact build contract and reproducible steps. **No claim
is made that the skipped tests pass**; they have not run here.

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
3. `pytest tests/memory -q` drops from 71 skips to 0 for this dependency (other
   environment skips may remain, e.g. live Ollama embeddings).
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

## Why it is still blocked here

- `command -v cargo` → not found.
- `command -v rustc` → not found.
- `rust/target` is absent (nothing has been compiled).
- `maturin 1.16.0` is installed, so only the Rust toolchain is missing.

Until step 3 above runs, treat every `tests/memory` skip as **unverified**, not
as a pass.
