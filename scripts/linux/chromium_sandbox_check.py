#!/usr/bin/env python3
"""Launch Playwright Chromium under the server unit's sandbox restrictions.

Audit Fix 4 left one question open: can the browser NICO drives actually run
inside ``openjarvis.service`` with ``NoNewPrivileges=true``,
``ProtectSystem=strict`` and ``PrivateTmp=true`` on Ubuntu 24.04? This script
answers it on a real Linux host. Run it through ``systemd-run`` with those
properties (the Ubuntu job in ``.github/workflows/linux-server.yml`` does);
running it directly does not test the sandbox.

It prints one JSON object and exits 0 only when Chromium launched, loaded a
page, evaluated script and closed. It never passes ``--no-sandbox``: a browser
that only starts with its sandbox disabled is a failure here, not a fix.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

PAGE = "data:text/html,<title>nico</title><p id=value>hello</p>"


def _read(path: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def _no_new_privs() -> bool:
    """Whether this process already runs with ``no_new_privs`` set."""
    for line in _read("/proc/self/status").splitlines():
        if line.startswith("NoNewPrivs:"):
            return line.split(":", 1)[1].strip() == "1"
    return False


def _unprivileged_userns_restricted() -> str:
    """Ubuntu 24.04 restricts unprivileged user namespaces through sysctl."""
    value = _read("/proc/sys/kernel/apparmor_restrict_unprivileged_userns")
    if value:
        return value
    return _read("/proc/sys/kernel/unprivileged_userns_clone") or "unknown"


def main() -> int:
    result: dict[str, object] = {
        "ok": False,
        "user": os.environ.get("USER") or os.environ.get("LOGNAME") or "",
        "no_new_privs": _no_new_privs(),
        "apparmor_restrict_unprivileged_userns": (_unprivileged_userns_restricted()),
        "error": "",
    }
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        result["error"] = (
            "Playwright is not installed; install the browser extra first "
            "(uv sync --extra browser && uv run playwright install chromium)"
        )
        print(json.dumps(result, indent=2, sort_keys=True))
        return 1

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.goto(PAGE)
                value = page.evaluate("document.getElementById('value').textContent")
                if value != "hello":
                    raise RuntimeError(f"unexpected page value: {value!r}")
                result["user_agent"] = page.evaluate("navigator.userAgent")
            finally:
                browser.close()
    except Exception as exc:  # noqa: BLE001 - the message is the result
        message = str(exc).strip().splitlines()
        result["error"] = message[0] if message else repr(exc)
        print(json.dumps(result, indent=2, sort_keys=True))
        return 1

    result["ok"] = True
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
