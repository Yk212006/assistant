"""The authenticated actor behind one request.

NICO has one owner and several trusted devices. Authorization still has to know
*which* surface asked for an action: the owner at the keyboard, a paired phone,
an allow-listed WhatsApp contact, or an internal agent. This module is the one
place that representation lives, so the permission gateway and the audit log
agree about who acted.

Design
------
* A surface creates an :class:`Actor` only after it has authenticated its
  caller — a verified device token, an allow-listed WhatsApp contact, or the
  owner's own process. Nothing in a request body or header is used as identity.
* :func:`use_actor` publishes that actor for the duration of one request and
  resets the ContextVar in a ``finally`` block, so a failed action cannot leave
  an identity behind for the next request handled by the same thread.
* ContextVars are per-thread and per-task. Work that was not handed an actor
  sees ``None``: it never inherits the identity of whoever ran last, and a
  background task must be given an actor deliberately with :func:`copy_actor`
  if it is an authorised continuation of one.
* An unsolicited background thread or task that reads
  :func:`current_actor` therefore sees ``None``, which the permission gateway
  treats as "no authenticated subject" rather than as the owner.
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Dict, Iterator, Mapping, Optional

logger = logging.getLogger("openjarvis.security.actor")

#: The owner acting on this machine (CLI, desktop app, local API).
ACTOR_OWNER = "owner"
#: A phone or tablet that authenticated with its own device token.
ACTOR_MOBILE = "mobile"
#: An allow-listed WhatsApp contact.
ACTOR_WHATSAPP = "whatsapp"
#: An internal agent acting for the turn it was given.
ACTOR_AGENT = "agent"
#: The process itself, for maintenance it performs without a caller.
ACTOR_SYSTEM = "system"

ACTOR_TYPES = frozenset(
    {ACTOR_OWNER, ACTOR_MOBILE, ACTOR_WHATSAPP, ACTOR_AGENT, ACTOR_SYSTEM}
)

#: The role a paired device holds unless the owner assigns it another one. It
#: matches the ``trusted_device`` built-in: the user's own device, medium risk,
#: no role management. A device never silently becomes the owner.
DEFAULT_DEVICE_ROLE = "trusted_device"


@dataclass(frozen=True, slots=True)
class Actor:
    """One authenticated principal, with only what authorization needs.

    ``role`` is the role the authenticating surface grants; the RBAC policy's
    explicit assignment for :attr:`subject` always wins over it, so the owner
    can promote or demote a device without changing this module.
    """

    actor_type: str
    actor_id: str
    device_id: str = ""
    surface: str = ""
    role: str = ""

    def __post_init__(self) -> None:
        kind = str(self.actor_type or "").strip().lower()
        if kind not in ACTOR_TYPES:
            raise ValueError(f"Unknown actor type: {self.actor_type!r}")
        object.__setattr__(self, "actor_type", kind)
        object.__setattr__(self, "actor_id", str(self.actor_id or "").strip())
        object.__setattr__(self, "device_id", str(self.device_id or "").strip())
        object.__setattr__(self, "surface", str(self.surface or "").strip())
        object.__setattr__(self, "role", str(self.role or "").strip().lower())

    @property
    def subject(self) -> str:
        """The RBAC subject this actor resolves to.

        The shape is stable and namespaced so a device, a WhatsApp contact and
        an agent can never collide with each other or with the owner's own
        subject (which is the configured owner id, unchanged).
        """
        if self.actor_type == ACTOR_MOBILE:
            return f"mobile:{self.device_id or self.actor_id}"
        if self.actor_type == ACTOR_WHATSAPP:
            return f"whatsapp:{self.actor_id}"
        if self.actor_type == ACTOR_AGENT:
            # Existing policies assign agents by their bare id; keep that name.
            return self.actor_id
        return self.actor_id

    @property
    def decided_by(self) -> str:
        """The value an approval row records for this actor.

        It matches what the surfaces already wrote before P0-3
        (``mobile-web:<device>``), so approval rows and their security events
        name the same actor.
        """
        if self.actor_type == ACTOR_MOBILE:
            ident = self.device_id or self.actor_id
            return f"mobile-web:{ident}" if ident else "mobile-web"
        if self.actor_type == ACTOR_WHATSAPP:
            return "whatsapp"
        if self.actor_type == ACTOR_AGENT:
            return f"agent:{self.actor_id}" if self.actor_id else "agent"
        if self.actor_type == ACTOR_OWNER:
            return "local-user"
        return self.surface or self.actor_type

    @property
    def is_owner(self) -> bool:
        return self.role == "owner" or self.actor_type == ACTOR_OWNER

    def audit_fields(self) -> Dict[str, str]:
        """The identity fields a ``SecurityEvent`` records. Never a credential."""
        return {
            "actor_type": self.actor_type,
            "actor_id": self.actor_id,
            "device_id": self.device_id,
            "surface": self.surface,
        }

    def describe(self) -> str:
        """A short label for logs; carries no token, digest or pairing code."""
        if self.device_id:
            return f"{self.actor_type}:{self.actor_id} (device {self.device_id})"
        return f"{self.actor_type}:{self.actor_id or '-'}"


_current_actor: ContextVar[Optional[Actor]] = ContextVar(
    "openjarvis_actor", default=None
)


def current_actor() -> Optional[Actor]:
    """Return the actor of the current request, or ``None``."""
    return _current_actor.get()


def actor_subject() -> str:
    """Return the current actor's RBAC subject, or ``""`` when there is none."""
    actor = _current_actor.get()
    return actor.subject if actor is not None else ""


@contextmanager
def use_actor(actor: Optional[Actor]) -> Iterator[Optional[Actor]]:
    """Publish *actor* for one request and always restore the previous value.

    Every surface wraps its dispatch in this block, so success, an exception
    and a refusal all leave the context exactly as it was found.
    """
    token = _current_actor.set(actor)
    try:
        yield actor
    finally:
        _current_actor.reset(token)


def reset_actor() -> None:
    """Clear the actor for the current context (used by tests and teardown)."""
    _current_actor.set(None)


def copy_actor() -> Optional[Actor]:
    """Return the current actor for an explicitly authorised continuation.

    A thread or task spawned to continue this request must pass the result to
    :func:`use_actor` itself. Nothing inherits an actor implicitly, so an
    unrelated background job cannot pick up owner privileges.
    """
    return _current_actor.get()


def _field(item: Any, name: str) -> str:
    if isinstance(item, Mapping):
        return str(item.get(name, "") or "")
    return str(getattr(item, name, "") or "")


def owner_actor(owner_id: Any = "", *, surface: str = "cli") -> Actor:
    """The owner acting locally. Local authorization is unchanged."""
    ident = str(owner_id or "").strip() or "owner"
    return Actor(ACTOR_OWNER, ident, surface=surface, role="owner")


def mobile_actor(
    device: Any,
    *,
    surface: str = "mobile-web",
    role: str = DEFAULT_DEVICE_ROLE,
) -> Actor:
    """The device that authenticated with its own token.

    Raises :class:`ValueError` when no device id is available: an actor without
    a verified identity would be a guess, and a guess must not authorize.
    """
    ident = _field(device, "id").strip()
    if not ident:
        raise ValueError("A mobile actor requires an authenticated device id.")
    return Actor(ACTOR_MOBILE, ident, device_id=ident, surface=surface, role=role)


def whatsapp_actor(
    contact: Any,
    *,
    account: Any = "",
    surface: str = "whatsapp",
    role: str = DEFAULT_DEVICE_ROLE,
) -> Actor:
    """An allow-listed WhatsApp contact.

    Called only after the allow-list accepted the message; the contact is a
    person, never a device, so ``device_id`` stays empty.
    """
    ident = str(contact or "").strip()
    if not ident:
        raise ValueError("A WhatsApp actor requires an allow-listed contact.")
    label = f"{surface}:{account}" if str(account or "").strip() else surface
    return Actor(ACTOR_WHATSAPP, ident, surface=label, role=role)


def agent_actor(agent_id: Any, *, surface: str = "agent") -> Actor:
    """An internal agent continuing the turn it was given."""
    ident = str(agent_id or "").strip()
    if not ident:
        raise ValueError("An agent actor requires an agent id.")
    return Actor(ACTOR_AGENT, ident, surface=surface)


__all__ = [
    "ACTOR_AGENT",
    "ACTOR_MOBILE",
    "ACTOR_OWNER",
    "ACTOR_SYSTEM",
    "ACTOR_TYPES",
    "ACTOR_WHATSAPP",
    "Actor",
    "DEFAULT_DEVICE_ROLE",
    "actor_subject",
    "agent_actor",
    "copy_actor",
    "current_actor",
    "mobile_actor",
    "owner_actor",
    "reset_actor",
    "use_actor",
    "whatsapp_actor",
]
