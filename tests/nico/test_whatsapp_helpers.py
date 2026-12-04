"""Allow-list and JID helpers used by the NICO WhatsApp service."""

from __future__ import annotations

import pytest

from openjarvis.nico.whatsapp import NicoWhatsAppError, is_group_jid, parse_allowlist


def test_no_allowlist_configured_is_empty_not_an_error():
    assert parse_allowlist(None) == []


def test_a_comma_separated_allowlist_is_normalized_to_digits():
    assert parse_allowlist(" +1 555 123 4567 , 15559876543 ") == [
        "15551234567",
        "15559876543",
    ]


def test_an_allowlist_of_the_wrong_type_is_refused():
    with pytest.raises(NicoWhatsAppError):
        parse_allowlist(42)


def test_group_jids_are_recognized_and_contacts_are_not():
    assert is_group_jid("120363000000000000@g.us") is True
    assert is_group_jid("15551234567@s.whatsapp.net") is False
    assert is_group_jid(None) is False
