"""Bridge artefact and dependency handling.

The setup path is where a missing Node runtime, a missing ``npm``, a failed
install, an unbuilt bridge or an unreadable directory used to escape as a raw
exception. Every case here asserts the *reported* outcome: a typed setup error
with a precise ``kind``, no leaked path or recipient, and no half-started
process left behind. No network, no Node and no WhatsApp account is involved.

The module is looked up through :func:`_mod` on every use instead of being
imported once: the agent tool resolver reloads ``openjarvis.channels.*`` when a
test clears the registry, and a class captured at import time would then be a
different object from the one the channel raises, so ``pytest.raises`` and
``monkeypatch.setattr`` would silently miss it.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

SENSITIVE_JID = "15551234567@s.whatsapp.net"


def _mod() -> Any:
    """The channel module as it currently exists in ``sys.modules``."""
    import openjarvis.channels.whatsapp_baileys as module

    return module


def _bundled(tmp_path: Path, *, build: bool = True, source: bool = False) -> Path:
    """A stand-in for the packaged bridge directory."""
    bundled = tmp_path / "bundled"
    bundled.mkdir()
    (bundled / "package.json").write_text('{"name": "whatsapp-baileys-bridge"}')
    (bundled / "package-lock.json").write_text('{"lockfileVersion": 3}')
    if build:
        (bundled / "dist").mkdir()
        (bundled / "dist" / "bridge.js").write_text("// shipped build\n")
    if source:
        (bundled / "src").mkdir()
        (bundled / "src" / "bridge.ts").write_text("export const version = 1;\n")
        (bundled / "tsconfig.json").write_text("{}")
    return bundled


def _channel(tmp_path: Path) -> Any:
    module = _mod()
    channel = module.WhatsAppBaileysChannel(auth_dir=str(tmp_path / "auth"))
    channel._runtime_dir = tmp_path / "runtime"
    return channel


def _status(channel: Any) -> str:
    status = channel.status()
    return str(getattr(status, "value", status))


@pytest.fixture
def bundle(tmp_path, monkeypatch):
    """Point the channel at a temporary bundled bridge and pretend Node exists."""
    module = _mod()
    bundled = _bundled(tmp_path)
    monkeypatch.setattr(module, "_BRIDGE_SRC", bundled)
    monkeypatch.setattr(module.shutil, "which", lambda name: f"/usr/bin/{name}")
    return bundled


@pytest.fixture
def no_install(monkeypatch):
    """Dependencies are already valid: no install is attempted."""
    monkeypatch.setattr(
        _mod().WhatsAppBaileysChannel,
        "_install_needed",
        staticmethod(lambda runtime: False),
    )


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------


def test_a_missing_node_runtime_is_reported_as_node_missing(tmp_path, monkeypatch):
    module = _mod()
    monkeypatch.setattr(module.shutil, "which", lambda name: None)
    channel = _channel(tmp_path)

    with pytest.raises(module.BridgeSetupError) as caught:
        channel._ensure_bridge()

    assert caught.value.kind == "node-missing"
    assert "Node.js" in str(caught.value)
    # Nothing was created for a runtime that could never have worked.
    assert not channel._runtime_dir.exists()


def test_a_missing_npm_is_reported_before_any_install_runs(
    tmp_path, bundle, monkeypatch
):
    module = _mod()
    monkeypatch.setattr(
        module.shutil,
        "which",
        lambda name: "/usr/bin/node" if name == "node" else None,
    )

    def _never(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("no install command may run without npm")

    monkeypatch.setattr(module.subprocess, "run", _never)
    channel = _channel(tmp_path)

    with pytest.raises(module.BridgeSetupError) as caught:
        channel._ensure_bridge()

    assert caught.value.kind == "npm-missing"
    assert "npm" in str(caught.value)


def test_a_failed_install_is_classified_and_redacted(tmp_path, bundle, monkeypatch):
    module = _mod()
    monkeypatch.setattr(
        module.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=1,
            stdout="",
            stderr=f"npm ERR! could not resolve {SENSITIVE_JID}\n",
        ),
    )
    channel = _channel(tmp_path)

    with pytest.raises(module.BridgeSetupError) as caught:
        channel._ensure_bridge()

    assert caught.value.kind == "install-failed"
    assert "15551234567" not in str(caught.value)
    assert SENSITIVE_JID not in str(caught.value)


def test_a_missing_entry_point_is_reported_not_ignored(tmp_path, bundle, no_install):
    module = _mod()
    (bundle / "dist" / "bridge.js").unlink()
    channel = _channel(tmp_path)

    with pytest.raises(module.BridgeSetupError) as caught:
        channel._ensure_bridge()

    assert caught.value.kind == "entry-point-missing"
    assert "dist/bridge.js" in str(caught.value)


def test_an_unreadable_directory_is_a_setup_error(tmp_path, bundle, monkeypatch):
    module = _mod()

    def _denied(*args: Any, **kwargs: Any) -> Any:
        raise OSError(13, "permission denied")

    monkeypatch.setattr(module.shutil, "copy2", _denied)
    channel = _channel(tmp_path)

    with pytest.raises(module.BridgeSetupError) as caught:
        channel._ensure_bridge()

    assert caught.value.kind == "copy-failed"
    # The classification is kept, the path it came from is not.
    assert "PermissionError" in str(caught.value)
    assert str(tmp_path) not in str(caught.value)


# ---------------------------------------------------------------------------
# Dependencies
# ---------------------------------------------------------------------------


def test_installed_dependencies_are_installed_from_the_lockfile_once(
    tmp_path, bundle, monkeypatch
):
    module = _mod()
    commands: List[List[str]] = []

    def _install(command: List[str], **kwargs: Any) -> Any:
        commands.append(list(command))
        modules = Path(kwargs["cwd"]) / "node_modules"
        modules.mkdir(parents=True, exist_ok=True)
        (modules / ".package-lock.json").write_text("{}")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(module.subprocess, "run", _install)
    channel = _channel(tmp_path)

    entry = channel._ensure_bridge()

    assert entry == channel._runtime_dir / "dist" / "bridge.js"
    assert entry.is_file()
    assert commands == [["/usr/bin/npm", "ci", "--omit=dev"]]

    # A second connection reuses what is already installed: no reinstall, no
    # recopy and no second build.
    channel._ensure_bridge()
    assert commands == [["/usr/bin/npm", "ci", "--omit=dev"]]


def test_the_entry_point_is_reused_when_the_runtime_is_already_current(
    tmp_path, bundle, no_install, monkeypatch
):
    module = _mod()
    monkeypatch.setattr(
        module.subprocess,
        "run",
        lambda *args, **kwargs: pytest.fail("no build or install may run"),
    )
    channel = _channel(tmp_path)

    first = channel._ensure_bridge()
    marker = first.stat().st_mtime_ns
    second = channel._ensure_bridge()

    assert first == second
    assert second.stat().st_mtime_ns == marker


# ---------------------------------------------------------------------------
# Building from source
# ---------------------------------------------------------------------------


def test_a_missing_build_is_compiled_from_the_shipped_source(
    tmp_path, monkeypatch, no_install
):
    module = _mod()
    bundled = _bundled(tmp_path, build=False, source=True)
    monkeypatch.setattr(module, "_BRIDGE_SRC", bundled)
    monkeypatch.setattr(module.shutil, "which", lambda name: f"/usr/bin/{name}")
    channel = _channel(tmp_path)
    compiler = channel._runtime_dir / "node_modules" / "typescript" / "bin" / "tsc"
    compiler.parent.mkdir(parents=True)
    compiler.write_text("// tsc\n")

    seen: Dict[str, Any] = {}

    def _compile(command: List[str], **kwargs: Any) -> Any:
        seen["command"] = list(command)
        output = Path(kwargs["cwd"]) / "dist"
        output.mkdir(exist_ok=True)
        (output / "bridge.js").write_text("// compiled\n")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(module.subprocess, "run", _compile)

    entry = channel._ensure_bridge()

    assert entry.read_text() == "// compiled\n"
    assert seen["command"] == ["node", str(compiler)]


def test_a_failed_build_is_reported(tmp_path, monkeypatch, no_install):
    module = _mod()
    bundled = _bundled(tmp_path, build=False, source=True)
    monkeypatch.setattr(module, "_BRIDGE_SRC", bundled)
    monkeypatch.setattr(module.shutil, "which", lambda name: f"/usr/bin/{name}")
    channel = _channel(tmp_path)
    compiler = channel._runtime_dir / "node_modules" / "typescript" / "bin" / "tsc"
    compiler.parent.mkdir(parents=True)
    compiler.write_text("// tsc\n")
    monkeypatch.setattr(
        module.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=2, stdout="", stderr="error TS1005: ';' expected\n"
        ),
    )

    with pytest.raises(module.BridgeSetupError) as caught:
        channel._ensure_bridge()

    assert caught.value.kind == "build-failed"
    assert "TS1005" in str(caught.value)


# ---------------------------------------------------------------------------
# connect() containment
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("error", ["bridge-setup", "os-error"])
def test_connect_contains_a_setup_failure_and_starts_nothing(
    tmp_path, monkeypatch, error
):
    module = _mod()

    def _fail(self: Any) -> Path:
        if error == "bridge-setup":
            raise module.BridgeSetupError("node-missing", "Node.js is required.")
        raise OSError(28, "no space left on device")

    monkeypatch.setattr(module.WhatsAppBaileysChannel, "_ensure_bridge", _fail)
    monkeypatch.setattr(
        module.subprocess, "Popen", lambda *a, **k: pytest.fail("no spawn")
    )
    channel = _channel(tmp_path)

    channel.connect()

    detail = channel.status_detail()
    assert _status(channel) == "error"
    assert detail["error"] is True
    assert detail["process"] == "none"
    assert detail["qr_pending"] is False
    assert channel._process is None
    assert channel._reader_thread is None


def test_a_contained_setup_failure_can_be_retried(tmp_path, monkeypatch):
    module = _mod()
    calls: List[int] = []

    def _fail(self: Any) -> Path:
        calls.append(1)
        raise module.BridgeSetupError(
            "entry-point-missing", "dist/bridge.js is missing."
        )

    monkeypatch.setattr(module.WhatsAppBaileysChannel, "_ensure_bridge", _fail)
    channel = _channel(tmp_path)

    channel.connect()
    channel.connect()

    assert len(calls) == 2
    assert _status(channel) == "error"


def test_connect_does_not_swallow_a_control_flow_interrupt(tmp_path, monkeypatch):
    module = _mod()

    def _interrupt(self: Any) -> Path:
        raise KeyboardInterrupt

    monkeypatch.setattr(module.WhatsAppBaileysChannel, "_ensure_bridge", _interrupt)
    channel = _channel(tmp_path)

    with pytest.raises(KeyboardInterrupt):
        channel.connect()

    assert _status(channel) == "disconnected"


def test_a_setup_error_never_leaves_a_process_reference(tmp_path, bundle, monkeypatch):
    module = _mod()
    monkeypatch.setattr(
        module.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=1, stdout="", stderr=""),
    )
    channel = _channel(tmp_path)
    bridge: Optional[Any] = None

    channel.connect()

    bridge = channel._process
    assert bridge is None
    assert channel.status_detail()["process"] == "none"
