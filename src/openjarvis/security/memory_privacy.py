"""Memory privacy guard — credentials must never become ordinary memories.

A personal assistant that "remembers everything" will eventually be handed a
password, an API key or a session token. Storing that as a memory fact means
the secret is then recalled into model context, exported in backups and shown
in the UI. This module is the deterministic floor that prevents it:

* every memory write goes through :func:`guard_memory_write`;
* detection is pure Python regex plus a Luhn check, so it cannot be disabled by
  a missing optional dependency or a native-module failure;
* matches are reported by *kind only* — the secret value is never echoed into
  logs, errors or audit records.

Enforcement is enabled by the NICO profile (``nico.memory_privacy_enabled``).
When it is off — a plain OpenJarvis install — the helpers are inert, so the
foundation behaves exactly as before.
"""

from __future__ import annotations

import logging
import re
import threading
from typing import Dict, List, Optional, Pattern, Tuple

logger = logging.getLogger(__name__)


class MemoryPrivacyError(ValueError):
    """Raised when text that must not be stored as memory contains a secret."""


# (label, pattern). Labels are safe to log; matched text never is.
_SECRET_PATTERNS: Tuple[Tuple[str, Pattern[str]], ...] = (
    ("openai/llm api key", re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}")),
    ("anthropic api key", re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{16,}")),
    ("github token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}")),
    ("github fine-grained token", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}")),
    ("aws access key id", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("google api key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b")),
    ("slack token", re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}")),
    ("stripe key", re.compile(r"\b[rs]k_(?:live|test)_[A-Za-z0-9]{16,}")),
    ("private key block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    (
        "jwt",
        re.compile(
            r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"
        ),
    ),
    (
        "credentialed url",
        re.compile(r"\b[a-z][a-z0-9+.\-]*://[^:/\s@]+:[^@\s]+@", re.IGNORECASE),
    ),
    (
        "labelled secret",
        re.compile(
            r"(?i)\b(?:password|passwd|pwd|passphrase|api[_\- ]?key|"
            r"secret[_\- ]?key|access[_\- ]?token|refresh[_\- ]?token|"
            r"auth[_\- ]?token|client[_\- ]?secret|private[_\- ]?key|"
            r"bearer)\b\s*(?::|=|\bis\b)\s*\S{8,}"
        ),
    ),
    (
        "authorization header",
        re.compile(r"(?i)\bauthorization\s*:\s*(?:bearer|basic|token)\s+\S{8,}"),
    ),
)

_CARD_CANDIDATE = re.compile(r"\b(?:\d[ -]?){15,19}\b")

_ENFORCED = False
_LOCK = threading.RLock()


def enable_memory_privacy(enabled: bool = True) -> None:
    """Turn credential rejection on or off for this process."""
    global _ENFORCED
    with _LOCK:
        _ENFORCED = bool(enabled)


def memory_privacy_enforced() -> bool:
    """Return whether memory writes currently reject credential material."""
    return _ENFORCED


def _luhn_valid(digits: str) -> bool:
    total = 0
    parity = len(digits) % 2
    for index, char in enumerate(digits):
        value = int(char)
        if index % 2 == parity:
            value *= 2
            if value > 9:
                value -= 9
        total += value
    return total % 10 == 0


def detect_secret(text: str) -> Optional[str]:
    """Return the *kind* of credential found in *text*, or ``None``.

    The returned label deliberately contains no part of the match.
    """
    if not text:
        return None
    for label, pattern in _SECRET_PATTERNS:
        if pattern.search(text):
            return label
    for candidate in _CARD_CANDIDATE.finditer(text):
        digits = re.sub(r"\D", "", candidate.group(0))
        if 15 <= len(digits) <= 19 and _luhn_valid(digits):
            return "payment card number"
    return None


def guard_memory_write(text: str, *, enforced: Optional[bool] = None) -> None:
    """Raise :class:`MemoryPrivacyError` if *text* contains a credential.

    ``enforced`` overrides the process flag (used by tests and by the NICO
    memory service, which enforces unconditionally).
    """
    active = memory_privacy_enforced() if enforced is None else bool(enforced)
    if not active:
        return
    label = detect_secret(text)
    if label:
        logger.warning("Blocked a memory write containing a %s", label)
        raise MemoryPrivacyError(
            f"Refusing to store memory: it appears to contain a {label}. "
            "Credentials belong in the vault, not in memory."
        )


def scan_batch(texts: List[str], *, enforced: Optional[bool] = None) -> Dict[str, int]:
    """Split *texts* into kept/rejected counts without storing anything."""
    active = memory_privacy_enforced() if enforced is None else bool(enforced)
    kept = 0
    rejected = 0
    for text in texts:
        if active and detect_secret(text):
            rejected += 1
        else:
            kept += 1
    return {"kept": kept, "rejected": rejected}


__all__ = [
    "MemoryPrivacyError",
    "detect_secret",
    "enable_memory_privacy",
    "guard_memory_write",
    "memory_privacy_enforced",
    "scan_batch",
]
