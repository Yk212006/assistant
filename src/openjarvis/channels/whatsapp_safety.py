"""Log-safe rendering of WhatsApp identifiers.

Two things must never reach a log line, a status payload, an audit record or a
persisted notification row:

* a complete recipient phone number;
* a raw WhatsApp JID (``15551234567@s.whatsapp.net``).

Both appear far more often than they look like they do, because Baileys puts
them inside provider error strings: ``Send failed: 15551234567@s.whatsapp.net
is not on WhatsApp``. Sanitising at the boundary of every log statement is the
only way a provider message can be logged at all and still be safe.

The helpers here are deliberately conservative: they keep the diagnostic shape
of a message (``Send failed: ***@s.whatsapp.net is not on WhatsApp``) and drop
the identifier. They are pure functions with no configuration, so they can be
used from the channel, the NICO policy layer, the notifier and the scheduler
without importing each other.
"""

from __future__ import annotations

import re

#: The longest identifier-like run we keep. Anything longer is a base64 blob,
#: a session key or a token, never useful diagnostic context.
MAX_TEXT_CHARS = 512

#: ``digits@server`` -- a WhatsApp JID. The server part is not sensitive (it
#: says which namespace the id belongs to) and keeping it preserves the
#: distinction between an individual and a group JID.
_JID = re.compile(r"(?<![\w.+-])\+?(\d{5,20})(?=@)")
#: A run of digits that reads as a phone number. Word boundaries keep it from
#: eating the digits out of ``wamid.AB12`` while still catching ``+1 555 123``
#: and ``15551234567``. Separators are consumed so ``1-555-123-4567`` is one
#: identifier rather than four fragments of it.
_PHONE = re.compile(r"(?<![\w.+-])\+?\d[\d\s().-]{5,22}\d(?![\w.+-])")
#: Long opaque runs: QR payloads, session keys, provider tokens.
_TOKENS = re.compile(r"[A-Za-z0-9+/=_-]{40,}")


def mask_contact(value: object) -> str:
    """Return a log-safe hint of a contact number or JID.

    ``15551234567`` becomes ``***67``: enough to correlate two log lines about
    the same contact, never enough to reconstruct the number. A value too short
    to be a phone number is fully masked rather than partially revealed.
    """
    text = str(value or "").strip()
    digits = re.sub(r"\D", "", text.split("@", 1)[0])
    if len(digits) < 7:
        return "***"
    return f"***{digits[-2:]}"


def sanitize(value: object, *, limit: int = MAX_TEXT_CHARS) -> str:
    """Return *value* with identifiers removed, safe to log.

    The transformation is idempotent and never raises: a non-string value is
    rendered with ``str`` and a failure to render it still produces a usable
    placeholder, because this runs inside error paths.
    """
    try:
        text = str(value or "")
    except Exception:  # pragma: no cover - a hostile __str__ is not our problem
        return "[unrenderable]"
    text = " ".join(text.split())
    text = _JID.sub("***", text)
    text = _PHONE.sub("***", text)
    text = _TOKENS.sub("[redacted]", text)
    if limit > 0 and len(text) > limit:
        text = text[: max(limit - 3, 0)].rstrip() + "..."
    return text


def sanitize_error_code(value: object) -> str:
    """Return a short, machine-safe classification (no identifiers at all)."""
    text = re.sub(r"[^a-z0-9._-]+", "-", str(value or "").strip().lower())
    return text.strip("-")[:64] or "unknown"


__all__ = ["MAX_TEXT_CHARS", "mask_contact", "sanitize", "sanitize_error_code"]
