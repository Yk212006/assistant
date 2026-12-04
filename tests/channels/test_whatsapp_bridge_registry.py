"""The bridge's client-id deduplication and stdin validation, against the real
compiled modules.

``test_whatsapp_bridge_registry.cjs`` drives the TypeScript registry that
decides whether a retried key is sent again, replayed or released.
``test_whatsapp_bridge_protocol_input.cjs`` drives the stdin validator that
keeps a malformed line from terminating the reader. Both need Node and a built
bridge, so these tests skip when either is missing instead of reporting a false
pass.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
DIST = ROOT / "src" / "openjarvis" / "channels" / "whatsapp_baileys_bridge" / "dist"
REGISTRY_SCRIPT = Path(__file__).with_name("test_whatsapp_bridge_registry.cjs")
INPUT_SCRIPT = Path(__file__).with_name("test_whatsapp_bridge_protocol_input.cjs")
BUILT = (DIST / "send_registry.js", DIST / "protocol_input.js")

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None or not all(path.is_file() for path in BUILT),
    reason="needs Node and a built bridge (cd bridge && npm run build)",
)


def _run(script: Path) -> None:
    completed = subprocess.run(
        ["node", "--test", str(script)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_the_bridge_deduplicates_sends_by_client_id():
    _run(REGISTRY_SCRIPT)


def test_the_bridge_rejects_malformed_stdin_lines():
    _run(INPUT_SCRIPT)
