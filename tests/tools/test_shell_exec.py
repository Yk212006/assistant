"""Tests for the shell_exec tool.

Tests mock the Rust backend to verify the Python wrapper handles
the Rust output format correctly:
    "Exit code: {code}\\n--- stdout ---\\n{stdout}\\n--- stderr ---\\n{stderr}"
"""

from __future__ import annotations

import importlib
import os
import shlex
import subprocess
import sys
import time
from unittest.mock import MagicMock, patch

import pytest

from openjarvis._rust_bridge import RUST_AVAILABLE
from openjarvis.core import get_python_executable
from openjarvis.tools.shell_exec import _MAX_OUTPUT_BYTES, ShellExecTool


def _rust_output(stdout: str = "", stderr: str = "", code: int = 0) -> str:
    """Build the Rust shell_exec output format."""
    return f"Exit code: {code}\n--- stdout ---\n{stdout}\n--- stderr ---\n{stderr}"


def _rust_payload(
    stdout: str = "",
    stderr: str = "",
    code: int = 0,
    *,
    timed_out: bool = False,
    truncated: bool = False,
) -> dict:
    """Build the structured reply the Rust backend returns.

    The extension returns a mapping (content plus exit status and flags) so the
    wrapper never re-parses human-readable text to learn what happened.
    """
    return {
        "content": _rust_output(stdout, stderr, code),
        "stdout": stdout,
        "stderr": stderr,
        "returncode": code,
        "timed_out": timed_out,
        "truncated": truncated,
        "timeout_seconds": 30,
    }


def _python_command(script: str) -> str:
    """Quote a Python one-liner for this platform's shell."""
    executable = get_python_executable()
    if os.name == "nt":
        return subprocess.list2cmdline([executable, "-c", script])
    return f"{shlex.quote(executable)} -c {shlex.quote(script)}"


def _make_mock_rust(side_effect=None, return_value=None):
    """Create a mock Rust module with a ShellExecTool that returns *return_value*
    or raises via *side_effect*."""
    mock_tool_instance = MagicMock()
    if side_effect is not None:
        mock_tool_instance.execute.side_effect = side_effect
    else:
        mock_tool_instance.execute.return_value = return_value
    mock_shell_cls = MagicMock(return_value=mock_tool_instance)
    mock_mod = MagicMock()
    mock_mod.ShellExecTool = mock_shell_cls
    return mock_mod


class TestShellExecTool:
    def test_registered_via_tools_package_import(self):
        import openjarvis.tools as tools_pkg
        from openjarvis.core.registry import ToolRegistry

        sys.modules.pop("openjarvis.tools.shell_exec", None)
        importlib.reload(tools_pkg)

        assert ToolRegistry.contains("shell_exec")

    def test_spec(self):
        tool = ShellExecTool()
        assert tool.spec.name == "shell_exec"
        assert tool.spec.category == "system"
        assert tool.spec.requires_confirmation is True
        assert tool.spec.timeout_seconds == 60.0
        assert "code:execute" in tool.spec.required_capabilities
        assert "command" in tool.spec.parameters["properties"]
        assert "command" in tool.spec.parameters["required"]

    def test_no_command(self):
        tool = ShellExecTool()
        result = tool.execute(command="")
        assert result.success is False
        assert "No command" in result.content

    def test_no_command_param(self):
        tool = ShellExecTool()
        result = tool.execute()
        assert result.success is False
        assert "No command" in result.content

    def test_simple_echo(self):
        mock_mod = _make_mock_rust(
            return_value=_rust_payload(stdout="hello\n"),
        )
        tool = ShellExecTool()
        with patch(
            "openjarvis._rust_bridge.get_rust_module",
            return_value=mock_mod,
        ):
            result = tool.execute(command="echo hello")
        assert result.success is True
        assert "hello" in result.content
        assert "--- stdout ---" in result.content

    def test_capture_stderr(self):
        mock_mod = _make_mock_rust(
            return_value=_rust_payload(stderr="error_msg\n"),
        )
        tool = ShellExecTool()
        with patch(
            "openjarvis._rust_bridge.get_rust_module",
            return_value=mock_mod,
        ):
            result = tool.execute(command="echo error_msg >&2")
        assert "error_msg" in result.content
        assert "--- stderr ---" in result.content

    def test_timeout_exceeded(self):
        """A command that outlives its timeout is terminated, not awaited."""
        started = time.monotonic()
        result = ShellExecTool().execute(
            command=_python_command("import time; time.sleep(30)"),
            timeout=1,
        )
        elapsed = time.monotonic() - started

        assert result.success is False
        assert "timed out" in result.content
        assert result.metadata["returncode"] == -1
        assert result.metadata["timeout_used"] == 1
        assert result.metadata["timed_out"] is True
        assert elapsed < 20, f"the timeout did not terminate the command ({elapsed})"

    def test_timeout_capped_at_max(self):
        """The timeout is capped in Python before it reaches the backend."""
        mock_mod = _make_mock_rust(
            return_value=_rust_payload(stdout="ok\n"),
        )
        tool = ShellExecTool()
        with patch(
            "openjarvis._rust_bridge.get_rust_module",
            return_value=mock_mod,
        ):
            result = tool.execute(command="echo ok", timeout=999)
        assert result.success is True
        assert result.metadata["timeout_used"] == 300

    def test_working_dir(self, tmp_path):
        mock_mod = _make_mock_rust(
            return_value=_rust_payload(stdout=str(tmp_path) + "\n"),
        )
        tool = ShellExecTool()
        with patch(
            "openjarvis._rust_bridge.get_rust_module",
            return_value=mock_mod,
        ):
            result = tool.execute(command="pwd", working_dir=str(tmp_path))
        assert result.success is True
        assert str(tmp_path) in result.content
        assert result.metadata["working_dir"] == str(tmp_path)

    def test_working_dir_not_exists(self):
        tool = ShellExecTool()
        result = tool.execute(command="echo hi", working_dir="/nonexistent/path")
        assert result.success is False
        assert "does not exist" in result.content

    def test_working_dir_not_directory(self, tmp_path):
        f = tmp_path / "file.txt"
        f.write_text("data", encoding="utf-8")
        tool = ShellExecTool()
        result = tool.execute(command="echo hi", working_dir=str(f))
        assert result.success is False
        assert "not a directory" in result.content

    def test_env_clearing(self):
        """Verify that arbitrary env vars are NOT passed through."""
        marker = "OPENJARVIS_TEST_SECRET_12345"
        os.environ[marker] = "leaked"
        try:
            result = ShellExecTool().execute(
                command=_python_command(
                    f"import os; print(os.environ.get({marker!r}, '<unset>'))"
                )
            )
        finally:
            os.environ.pop(marker, None)
        assert result.success is True, result.content
        assert "leaked" not in result.content
        assert "<unset>" in result.content

    def test_env_passthrough(self):
        """Verify that explicitly listed env vars ARE passed through."""
        marker = "OPENJARVIS_TEST_PASSTHROUGH_67890"
        os.environ[marker] = "allowed_value"
        try:
            result = ShellExecTool().execute(
                command=_python_command(
                    f"import os; print(os.environ.get({marker!r}, '<unset>'))"
                ),
                env_passthrough=[marker],
            )
        finally:
            os.environ.pop(marker, None)
        assert result.success is True, result.content
        assert "allowed_value" in result.content

    def test_returncode_in_metadata(self):
        mock_mod = _make_mock_rust(
            return_value=_rust_payload(stdout="ok\n"),
        )
        tool = ShellExecTool()
        with patch(
            "openjarvis._rust_bridge.get_rust_module",
            return_value=mock_mod,
        ):
            result = tool.execute(command="echo ok")
        assert result.success is True
        assert result.metadata["returncode"] == 0

    def test_nonzero_returncode(self):
        """A non-zero exit is a failed call, not a successful one.

        The mapping the backend returns carries the real exit status; the
        wrapper used to report every Rust reply as success=True with
        returncode 0, which made a failing command indistinguishable from a
        successful one.
        """
        mock_mod = _make_mock_rust(
            return_value=_rust_payload(code=42),
        )
        tool = ShellExecTool()
        with patch(
            "openjarvis._rust_bridge.get_rust_module",
            return_value=mock_mod,
        ):
            result = tool.execute(command="exit 42")
        assert result.success is False
        assert result.metadata["returncode"] == 42
        assert "Exit code: 42" in result.content

    def test_max_output_truncation(self):
        """Stdout exceeding 100 KB is truncated."""
        result = ShellExecTool().execute(
            command=_python_command("import sys; sys.stdout.write('A' * 200_000)")
        )
        assert result.success is True, result.content
        assert "truncated" in result.content
        assert len(result.content) < 200_000
        assert result.metadata["truncated"] is True

    def test_no_output(self):
        """Rust always returns the format string even when stdout/stderr are empty."""
        mock_mod = _make_mock_rust(
            return_value=_rust_payload(),
        )
        tool = ShellExecTool()
        with patch(
            "openjarvis._rust_bridge.get_rust_module",
            return_value=mock_mod,
        ):
            result = tool.execute(command="true")
        assert result.success is True
        assert "Exit code: 0" in result.content
        assert "--- stdout ---" in result.content
        assert "--- stderr ---" in result.content

    def test_tool_id(self):
        tool = ShellExecTool()
        assert tool.tool_id == "shell_exec"

    def test_to_openai_function(self):
        tool = ShellExecTool()
        fn = tool.to_openai_function()
        assert fn["type"] == "function"
        assert fn["function"]["name"] == "shell_exec"
        assert "command" in fn["function"]["parameters"]["properties"]

    def test_default_timeout_metadata(self):
        mock_mod = _make_mock_rust(
            return_value=_rust_payload(stdout="ok\n"),
        )
        tool = ShellExecTool()
        with patch(
            "openjarvis._rust_bridge.get_rust_module",
            return_value=mock_mod,
        ):
            result = tool.execute(command="echo ok")
        assert result.metadata["timeout_used"] == 30

    def test_rust_exception_sets_failure(self):
        """When the Rust backend raises an exception, Python sets success=False."""
        mock_mod = _make_mock_rust(
            side_effect=RuntimeError("Failed to execute: No such file or directory"),
        )
        tool = ShellExecTool()
        with patch(
            "openjarvis._rust_bridge.get_rust_module",
            return_value=mock_mod,
        ):
            result = tool.execute(command="/nonexistent_binary")
        assert result.success is False
        assert result.metadata["returncode"] == -1


class TestSanitizedEnvWindowsKeys:
    """Regression for #789: the Python fallback's env allowlist was
    POSIX-focused ("PATH", "HOME", "USER", "LANG", "TERM") and omitted
    variables Windows needs for basic process bootstrapping -- missing
    SystemRoot breaks Winsock/DNS init for any network-touching command
    (git, curl, pip, npm all fail with "getaddrinfo() thread failed to
    start"), and missing LOCALAPPDATA makes the Windows Store Python
    launcher provision a ~170MB Python\\ folder in the cwd instead of
    finding the real interpreter.
    """

    def test_base_env_keys_include_windows_essentials(self):
        from openjarvis.tools.shell_exec import _WINDOWS_ENV_KEYS

        for key in (
            "SystemRoot",
            "SystemDrive",
            "COMSPEC",
            "PATHEXT",
            "TEMP",
            "TMP",
            "USERPROFILE",
            "LOCALAPPDATA",
            "APPDATA",
        ):
            assert key in _WINDOWS_ENV_KEYS, f"{key} missing from Windows keys"

    def test_windows_keys_are_only_enabled_on_windows(self):
        from openjarvis.tools.shell_exec import _BASE_ENV_KEYS, _WINDOWS_ENV_KEYS

        if os.name == "nt":
            assert set(_WINDOWS_ENV_KEYS) <= set(_BASE_ENV_KEYS)
        else:
            assert set(_WINDOWS_ENV_KEYS).isdisjoint(_BASE_ENV_KEYS)

    @pytest.mark.skipif(os.name != "nt", reason="requires a real Windows child")
    def test_windows_env_vars_reach_the_subprocess(self, monkeypatch):
        """End-to-end: with the Rust backend unavailable (forcing the
        Python sanitised-env fallback), a Windows-critical variable
        present in the host environment must actually reach the child
        process instead of being stripped."""
        monkeypatch.setenv("SystemRoot", r"C:\Windows")
        monkeypatch.setenv("LOCALAPPDATA", r"C:\Users\tester\AppData\Local")

        captured: dict = {}

        def _fake_run(*args, **kwargs):
            captured["env"] = kwargs.get("env")
            return subprocess.CompletedProcess(args, 0, stdout="ok\n", stderr="")

        tool = ShellExecTool()
        with (
            patch(
                "openjarvis._rust_bridge.get_rust_module",
                side_effect=ImportError("no rust module"),
            ),
            patch("subprocess.run", side_effect=_fake_run),
        ):
            result = tool.execute(command="echo ok")

        assert result.success is True
        env = captured["env"]
        assert env is not None
        assert env.get("SystemRoot") == r"C:\Windows"
        assert env.get("LOCALAPPDATA") == r"C:\Users\tester\AppData\Local"

    @pytest.mark.skipif(os.name != "nt", reason="requires a real Windows child")
    def test_real_windows_child_bootstraps_and_resolves_localhost(
        self, tmp_path, monkeypatch
    ):
        """Exercise the actual sanitized environment and Windows process path."""
        import json

        local_app_data = str(tmp_path / "LocalAppData")
        monkeypatch.setenv("LOCALAPPDATA", local_app_data)
        probe = (
            "import json, os, socket; "
            "addresses = socket.getaddrinfo('localhost', 80); "
            "print(json.dumps({"
            "'SystemRoot': os.environ.get('SystemRoot'), "
            "'LOCALAPPDATA': os.environ.get('LOCALAPPDATA'), "
            "'dns_ok': bool(addresses)}))"
        )
        command = subprocess.list2cmdline([sys.executable, "-c", probe])

        with patch(
            "openjarvis._rust_bridge.get_rust_module",
            side_effect=ImportError("force Python fallback"),
        ):
            result = ShellExecTool().execute(command=command)

        assert result.success is True, result.content
        stdout = result.content.split("=== STDOUT ===\n", 1)[1].splitlines()[0]
        payload = json.loads(stdout)
        assert payload["SystemRoot"] == os.environ["SystemRoot"]
        assert payload["LOCALAPPDATA"] == local_app_data
        assert payload["dns_ok"] is True


class TestShellBackendContract:
    """Execution semantics both backends must keep, exercised end to end.

    These are the behaviours the four former skip guards said were missing: a
    real timeout, environment isolation, ``env_passthrough`` and output
    truncation. They run against whichever backend is installed, so the same
    assertions hold for the Rust backend and for the Python fallback.
    """

    @pytest.mark.skipif(not RUST_AVAILABLE, reason="compiled extension not installed")
    def test_the_rust_backend_serves_the_call(self):
        """The parity claims below are only meaningful if Rust ran them."""
        result = ShellExecTool().execute(command="echo rust-backend")
        assert result.success is True, result.content
        assert result.metadata["backend"] == "rust"
        assert "rust-backend" in result.content

    def test_output_exactly_at_the_limit_is_not_truncated(self):
        result = ShellExecTool().execute(
            command=_python_command(
                f"import sys; sys.stdout.write('A' * {_MAX_OUTPUT_BYTES})"
            )
        )
        assert result.success is True, result.content
        assert "truncated" not in result.content
        assert result.metadata["truncated"] is False
        assert result.content.count("A") >= _MAX_OUTPUT_BYTES

    def test_large_stdout_and_stderr_do_not_deadlock(self):
        script = (
            "import sys;"
            "sys.stdout.write('O' * 150000); sys.stdout.flush();"
            "sys.stderr.write('E' * 150000); sys.stderr.flush()"
        )
        started = time.monotonic()
        result = ShellExecTool().execute(command=_python_command(script))
        elapsed = time.monotonic() - started

        assert elapsed < 60, f"simultaneous output streams stalled ({elapsed}s)"
        assert "stdout truncated" in result.content
        assert "stderr truncated" in result.content

    def test_multibyte_output_is_truncated_at_a_character_boundary(self):
        # Written as bytes so the child emits UTF-8 ("é" twice) regardless of
        # the console codepage: 200,000 bytes, cut at 102,400.
        result = ShellExecTool().execute(
            command=_python_command(
                "import sys; sys.stdout.buffer.write(bytes([0xC3, 0xA9]) * 100_000)"
            )
        )
        assert result.success is True, result.content
        assert "stdout truncated" in result.content
        # A byte-count cut must not leave a replacement character behind.
        assert "\ufffd" not in result.content

    def test_a_disallowed_variable_is_not_passed_through(self):
        marker = "OPENJARVIS_TEST_NOT_LISTED_24680"
        os.environ[marker] = "not_allowed"
        try:
            result = ShellExecTool().execute(
                command=_python_command(
                    f"import os; print(os.environ.get({marker!r}, '<unset>'))"
                ),
                env_passthrough=[],
            )
        finally:
            os.environ.pop(marker, None)
        assert result.success is True, result.content
        assert "not_allowed" not in result.content
        assert "<unset>" in result.content

    def test_an_empty_passthrough_list_is_accepted(self):
        result = ShellExecTool().execute(command="echo ok", env_passthrough=[])
        assert result.success is True, result.content

    @pytest.mark.parametrize("name", ["", "1BAD", "WITH=EQ", "WITH-DASH", "SPACE NAME"])
    def test_invalid_env_names_are_rejected(self, name):
        result = ShellExecTool().execute(command="echo hi", env_passthrough=[name])
        assert result.success is False
        assert "not a valid" in result.content
        if name:
            assert name not in result.content

    def test_passthrough_must_be_a_list(self):
        result = ShellExecTool().execute(command="echo hi", env_passthrough="PATH")
        assert result.success is False
        assert "list" in result.content

    def test_a_secret_passed_as_a_name_is_not_echoed(self):
        """A caller that mistakes a value for a name must not leak it."""
        result = ShellExecTool().execute(
            command="echo hi", env_passthrough=["TOKEN=sup3r-s3cret-value"]
        )
        assert result.success is False
        assert "sup3r-s3cret-value" not in result.content

    def test_repeated_timeouts_leave_the_tool_usable(self):
        tool = ShellExecTool()
        for _ in range(2):
            timed_out = tool.execute(
                command=_python_command("import time; time.sleep(30)"), timeout=1
            )
            assert timed_out.success is False
            assert "timed out" in timed_out.content

        after = tool.execute(command="echo still-usable")
        assert after.success is True, after.content
        assert "still-usable" in after.content

    def test_a_failing_command_reports_a_failure(self):
        result = ShellExecTool().execute(
            command=_python_command("import sys; sys.exit(3)")
        )
        assert result.success is False
        assert result.metadata["returncode"] == 3
