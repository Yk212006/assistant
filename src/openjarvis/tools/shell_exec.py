"""Shell execution tool — run shell commands with security constraints."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any, List, Optional, Tuple

from openjarvis.core.registry import ToolRegistry
from openjarvis.core.types import ToolResult
from openjarvis.tools._stubs import BaseTool, ToolSpec

# Maximum output size per stream (100 KB)
_MAX_OUTPUT_BYTES = 102_400

# Maximum allowed timeout (seconds)
_MAX_TIMEOUT = 300

# Default timeout (seconds)
_DEFAULT_TIMEOUT = 30

# Environment variables always passed through on every platform.
_PORTABLE_ENV_KEYS = (
    "PATH",
    "HOME",
    "USER",
    "LANG",
    "TERM",
)

# Windows needs these to bootstrap ordinary child processes: missing
# SystemRoot breaks Winsock/DNS initialization, while missing LOCALAPPDATA
# can make the Store Python launcher provision a fresh interpreter in cwd.
# Keep them conditional so a POSIX host that happens to define similarly
# named variables does not expand the tool's minimal environment.
_WINDOWS_ENV_KEYS = (
    "SystemRoot",
    "SystemDrive",
    "COMSPEC",
    "PATHEXT",
    "TEMP",
    "TMP",
    "USERPROFILE",
    "LOCALAPPDATA",
    "APPDATA",
)
_BASE_ENV_KEYS = _PORTABLE_ENV_KEYS + (_WINDOWS_ENV_KEYS if os.name == "nt" else ())

# A passthrough entry is a variable *name*, never a value.
_ENV_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# Legacy Rust backends returned the formatted content instead of a mapping.
_EXIT_CODE_PATTERN = re.compile(r"^Exit code:\s*(-?\d+)")


@ToolRegistry.register("shell_exec")
class ShellExecTool(BaseTool):
    """Execute shell commands with a sanitised environment."""

    tool_id = "shell_exec"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="shell_exec",
            description=(
                "Execute a shell command and return its stdout/stderr."
                " Runs with a minimal environment for security."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "Shell command to execute.",
                    },
                    "timeout": {
                        "type": "integer",
                        "description": ("Timeout in seconds (default 30, max 300)."),
                    },
                    "working_dir": {
                        "type": "string",
                        "description": (
                            "Working directory for the command."
                            " Must exist and be a directory."
                        ),
                    },
                    "env_passthrough": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Additional environment variable names"
                            " to pass through from the host."
                        ),
                    },
                },
                "required": ["command"],
            },
            category="system",
            requires_confirmation=True,
            timeout_seconds=60.0,
            required_capabilities=["code:execute"],
        )

    def execute(self, **params: Any) -> ToolResult:
        command = params.get("command", "")
        if not command:
            return ToolResult(
                tool_name="shell_exec",
                content="No command provided.",
                success=False,
            )

        # Resolve timeout (capped at _MAX_TIMEOUT)
        timeout = params.get("timeout", _DEFAULT_TIMEOUT)
        try:
            timeout = int(timeout)
        except (TypeError, ValueError):
            timeout = _DEFAULT_TIMEOUT
        if timeout < 1:
            timeout = 1
        if timeout > _MAX_TIMEOUT:
            timeout = _MAX_TIMEOUT

        # Validate working_dir
        working_dir = params.get("working_dir")
        if working_dir is not None:
            wd_path = Path(working_dir)
            if not wd_path.exists():
                return ToolResult(
                    tool_name="shell_exec",
                    content=f"Working directory does not exist: {working_dir}",
                    success=False,
                )
            if not wd_path.is_dir():
                return ToolResult(
                    tool_name="shell_exec",
                    content=f"Working directory is not a directory: {working_dir}",
                    success=False,
                )

        # Validate env_passthrough before anything executes. A rejected name
        # must fail the call, not silently narrow it: a caller that asked for a
        # variable and silently did not get it would see the command behave
        # differently for reasons it cannot observe.
        passthrough, error = _validated_passthrough(params.get("env_passthrough"))
        if error is not None:
            return ToolResult(
                tool_name="shell_exec",
                content=error,
                success=False,
                metadata={
                    "returncode": -1,
                    "timeout_used": timeout,
                    "working_dir": working_dir,
                },
            )

        # Build sanitised environment (used by the Python fallback; the Rust
        # backend repeats the same allowlist itself).
        env: dict[str, str] = {}
        for key in _BASE_ENV_KEYS:
            val = os.environ.get(key)
            if val is not None:
                env[key] = val
        for key in passthrough:
            val = os.environ.get(key)
            if val is not None:
                env[key] = val

        try:
            from openjarvis._rust_bridge import get_rust_module

            _rust = get_rust_module()
            raw = _rust.ShellExecTool().execute(
                command, working_dir, timeout, passthrough
            )
        except ImportError:
            pass  # Fall through to subprocess below
        except TypeError:
            # An extension compiled before the timeout/env_passthrough
            # parameters existed: use the subprocess fallback rather than
            # failing a call the fallback can serve correctly.
            pass
        except Exception as exc:
            return ToolResult(
                tool_name="shell_exec",
                content=str(exc),
                success=False,
                metadata={
                    "returncode": -1,
                    "timeout_used": timeout,
                    "working_dir": working_dir,
                },
            )
        else:
            return _result_from_rust(raw, timeout=timeout, working_dir=working_dir)

        try:
            result = subprocess.run(
                command,
                # This tool executes shell commands after its confirmation gate.
                shell=True,  # nosec B602
                capture_output=True,
                text=True,
                timeout=timeout,
                cwd=working_dir,
                env=env,
            )
        except subprocess.TimeoutExpired:
            return ToolResult(
                tool_name="shell_exec",
                content=f"Command timed out after {timeout} seconds.",
                success=False,
                metadata={
                    "returncode": -1,
                    "timeout_used": timeout,
                    "working_dir": working_dir,
                    "timed_out": True,
                    "truncated": False,
                    "backend": "python",
                },
            )
        except PermissionError as exc:
            return ToolResult(
                tool_name="shell_exec",
                content=f"Permission denied: {exc}",
                success=False,
            )
        except OSError as exc:
            return ToolResult(
                tool_name="shell_exec",
                content=f"OS error: {exc}",
                success=False,
            )

        # Truncate output if needed
        stdout, stdout_truncated = _truncate(result.stdout, "stdout")
        stderr, stderr_truncated = _truncate(result.stderr, "stderr")

        # Format output
        sections: list[str] = []
        if stdout:
            sections.append(f"=== STDOUT ===\n{stdout}")
        if stderr:
            sections.append(f"=== STDERR ===\n{stderr}")
        content = "\n".join(sections) if sections else "(no output)"

        return ToolResult(
            tool_name="shell_exec",
            content=content,
            success=result.returncode == 0,
            metadata={
                "returncode": result.returncode,
                "timeout_used": timeout,
                "working_dir": working_dir,
                "timed_out": False,
                "truncated": stdout_truncated or stderr_truncated,
                "backend": "python",
            },
        )


def _validated_passthrough(
    raw: Any,
) -> Tuple[List[str], Optional[str]]:
    """Return ``(names, error)`` for an ``env_passthrough`` argument.

    Only variable *names* are accepted. The rejected text is never echoed: a
    caller that mistook a secret value for a name must not have it copied into
    the result, the logs or an exception.
    """
    if raw is None:
        return [], None
    if isinstance(raw, str) or not isinstance(raw, (list, tuple)):
        return [], "env_passthrough must be a list of environment variable names"
    names: List[str] = []
    for index, item in enumerate(raw):
        if not isinstance(item, str):
            return [], f"env_passthrough[{index}] must be a string"
        if not _ENV_NAME_PATTERN.match(item):
            return [], (
                f"env_passthrough[{index}] is not a valid environment variable name"
            )
        names.append(item)
    return names, None


def _truncate(value: str, stream: str) -> Tuple[str, bool]:
    """Cut *value* to the per-stream limit, marking the cut explicitly.

    The limit is a byte limit in both backends, so a multibyte stream is cut at
    the same place whether Rust or this fallback served the call. An incomplete
    trailing character is dropped rather than replaced, which keeps the result
    valid text (``errors="ignore"``).
    """
    encoded = value.encode("utf-8")
    if len(encoded) <= _MAX_OUTPUT_BYTES:
        return value, False
    kept = encoded[:_MAX_OUTPUT_BYTES].decode("utf-8", errors="ignore")
    return f"{kept}\n... ({stream} truncated)", True


def _result_from_rust(raw: Any, *, timeout: int, working_dir: Any) -> ToolResult:
    """Build a ``ToolResult`` from the Rust backend's reply.

    The current backend returns a mapping with the structured outcome. A
    string reply is still accepted for an extension compiled against the older
    contract, where only the formatted content crossed the boundary.
    """
    if isinstance(raw, dict):
        content = raw.get("content") or "(no output)"
        returncode = int(raw.get("returncode", -1))
        timed_out = bool(raw.get("timed_out", False))
        truncated = bool(raw.get("truncated", False))
    elif isinstance(raw, str):
        content = raw or "(no output)"
        match = _EXIT_CODE_PATTERN.match(content)
        returncode = int(match.group(1)) if match else -1
        timed_out = "timed out" in content
        truncated = "truncated" in content
    else:  # pragma: no cover - only a broken extension reaches this
        return ToolResult(
            tool_name="shell_exec",
            content=f"Unexpected shell backend reply: {type(raw).__name__}",
            success=False,
            metadata={"returncode": -1, "timeout_used": timeout},
        )

    return ToolResult(
        tool_name="shell_exec",
        content=content,
        success=returncode == 0 and not timed_out,
        metadata={
            "returncode": returncode,
            "timeout_used": timeout,
            "working_dir": working_dir,
            "timed_out": timed_out,
            "truncated": truncated,
            "backend": "rust",
        },
    )


__all__ = ["ShellExecTool"]
