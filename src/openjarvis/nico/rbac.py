"""NICO role-based access control.

The permission gateway decides *whether an action is approved*. RBAC decides
*whether this principal may take that class of action at all*, before any
approval is considered. Both layers are required: approval never overrides a
role that is not permitted, and a permitted role still needs approval for a
high-risk action.

Design
------
* A JSON policy file holds role definitions, subject assignments, revoked
  subjects and an audit trail. It is created lazily on first mutation.
* Roles inherit from a parent role (``extends``), so permissions widen without
  duplicating lists.
* Each role has a maximum risk tier plus optional tool allow/deny globs and an
  integration allow-list.
* Unknown subjects get the ``restricted_user`` role, never owner. Fail closed.
* ``lockdown()`` suspends every non-owner subject until cleared, for emergency
  access revocation.
* Enforcement is opt-in through ``nico.rbac_enforce`` so an existing install
  keeps working until roles are assigned.
"""

from __future__ import annotations

import fnmatch
import json
import logging
import threading
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger("openjarvis.nico.rbac")

_POLICY_VERSION = 1
_MAX_AUDIT = 500
_RISK_ORDER = {
    "read_only": 0,
    "low": 1,
    "medium": 2,
    "high": 3,
    "critical": 4,
}

#: The authenticated principal for the current request. Interfaces (PWA,
#: WhatsApp, CLI) set this before dispatching so the gateway can resolve the
#: subject without every call site threading it through.
current_subject: ContextVar[str] = ContextVar("nico_rbac_subject", default="")


class RbacError(RuntimeError):
    """Raised when a policy change is invalid."""


@dataclass(frozen=True)
class Role:
    """One role and its permissions."""

    name: str
    rank: int
    max_risk: str = "read_only"
    extends: str = ""
    allow_tools: Tuple[str, ...] = ()
    deny_tools: Tuple[str, ...] = ()
    integrations: Tuple[str, ...] = ("*",)
    can_manage_roles: bool = False
    description: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "rank": self.rank,
            "max_risk": self.max_risk,
            "extends": self.extends,
            "allow_tools": list(self.allow_tools),
            "deny_tools": list(self.deny_tools),
            "integrations": list(self.integrations),
            "can_manage_roles": self.can_manage_roles,
            "description": self.description,
        }


#: Built-in roles. Adding a role to the policy file replaces the built-in with
#: the same name; a policy may also define entirely new roles.
BUILTIN_ROLES: Dict[str, Role] = {
    "owner": Role(
        name="owner",
        rank=100,
        max_risk="critical",
        integrations=("*",),
        can_manage_roles=True,
        description="Full control, including role management and lockdown.",
    ),
    "administrator": Role(
        name="administrator",
        rank=80,
        max_risk="high",
        extends="trusted_device",
        allow_tools=("*",),
        integrations=("*",),
        description="High-risk actions; cannot change roles.",
    ),
    "trusted_device": Role(
        name="trusted_device",
        rank=60,
        max_risk="medium",
        allow_tools=("*",),
        integrations=("google", "github", "home_assistant", "whatsapp", "mobile"),
        description="The user's own paired devices.",
    ),
    "restricted_user": Role(
        name="restricted_user",
        rank=40,
        max_risk="low",
        deny_tools=(
            "shell_*",
            "code_*",
            "desktop_*",
            "google_*",
            "github_*",
            "home_assistant_*",
            "whatsapp_send",
            "channel_send",
            "model_pull",
        ),
        integrations=("weather",),
        description="Low-risk reads and conversation only.",
    ),
    "read_only": Role(
        name="read_only",
        rank=20,
        max_risk="read_only",
        allow_tools=(
            "*_search",
            "*_list",
            "*_status",
            "desktop_system",
            "desktop_windows",
            "desktop_apps",
            "desktop_processes",
            "web_search",
            "get_weather",
            "think",
            "calculator",
        ),
        integrations=("*",),
        description="Read-only tools; no writes of any kind.",
    ),
    "automation": Role(
        name="automation",
        rank=30,
        max_risk="low",
        allow_tools=(
            "memory_*",
            "schedule_*",
            "cancel_scheduled_task",
            "queue_action",
            "think",
            "calculator",
            "web_search",
            "text_to_speech",
            "audio_transcribe",
            "digest_collect",
        ),
        integrations=("weather", "home_assistant"),
        description="Scheduled agents; no interactive or destructive tools.",
    ),
}


@dataclass
class RbacDecision:
    """The result of one role check."""

    allowed: bool
    role: str
    reason: str
    risk: str = ""

    def describe(self) -> str:
        state = "allowed" if self.allowed else "denied"
        return f"role {self.role or '(none)'}: {state} ({self.reason})"


@dataclass
class RbacPolicy:
    """A loaded policy file with in-memory audit history."""

    path: Path
    roles: Dict[str, Role] = field(default_factory=dict)
    assignments: Dict[str, str] = field(default_factory=dict)
    revoked: List[str] = field(default_factory=list)
    locked_down: bool = False
    audit: List[Dict[str, Any]] = field(default_factory=list)
    default_role: str = "restricted_user"
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

    # -- loading -----------------------------------------------------------

    @classmethod
    def load(
        cls,
        path: Optional[Path] = None,
        *,
        default_subject: str = "",
    ) -> "RbacPolicy":
        target = path or default_policy_path()
        policy = cls(path=Path(target))
        policy.roles = dict(BUILTIN_ROLES)
        if default_subject:
            policy.assignments[default_subject] = "owner"
        if policy.path.exists():
            try:
                raw = json.loads(policy.path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise RbacError(f"Cannot read the RBAC policy: {exc}") from exc
            policy._apply(raw)
        return policy

    def _apply(self, raw: Dict[str, Any]) -> None:
        if not isinstance(raw, dict):
            raise RbacError("The RBAC policy must be a JSON object.")
        version = int(raw.get("version", 1) or 1)
        if version > _POLICY_VERSION:
            raise RbacError(
                f"RBAC policy version {version} is newer than this NICO "
                f"(supports {_POLICY_VERSION})."
            )
        for name, spec in (raw.get("roles") or {}).items():
            if not isinstance(spec, dict):
                raise RbacError(f"Role {name!r} must be an object.")
            base = self.roles.get(name) or BUILTIN_ROLES.get(name)
            merged = {
                "rank": int(spec.get("rank", getattr(base, "rank", 10))),
                "max_risk": str(
                    spec.get("max_risk", getattr(base, "max_risk", "read_only"))
                ),
                "extends": str(spec.get("extends", getattr(base, "extends", ""))),
                "allow_tools": tuple(
                    spec.get("allow_tools", getattr(base, "allow_tools", ())) or ()
                ),
                "deny_tools": tuple(
                    spec.get("deny_tools", getattr(base, "deny_tools", ())) or ()
                ),
                "integrations": tuple(
                    spec.get("integrations", getattr(base, "integrations", ("*",)))
                    or ()
                ),
                "can_manage_roles": bool(
                    spec.get(
                        "can_manage_roles",
                        getattr(base, "can_manage_roles", False),
                    )
                ),
                "description": str(
                    spec.get("description", getattr(base, "description", ""))
                ),
            }
            if merged["max_risk"] not in _RISK_ORDER:
                raise RbacError(
                    f"Role {name!r} has an invalid max_risk {merged['max_risk']!r}."
                )
            self.roles[str(name)] = Role(name=str(name), **merged)
        assignments = raw.get("assignments") or {}
        if not isinstance(assignments, dict):
            raise RbacError("RBAC assignments must be an object.")
        self.assignments = {
            str(subject): str(role) for subject, role in assignments.items()
        }
        self.revoked = [str(item) for item in raw.get("revoked", []) or []]
        self.locked_down = bool(raw.get("locked_down", False))
        self.default_role = str(raw.get("default_role", "restricted_user"))
        self.audit = [
            item for item in raw.get("audit", []) or [] if isinstance(item, dict)
        ][-_MAX_AUDIT:]

    # -- persistence -------------------------------------------------------

    def to_dict(self) -> Dict[str, Any]:
        return {
            "version": _POLICY_VERSION,
            "default_role": self.default_role,
            "locked_down": self.locked_down,
            "assignments": dict(self.assignments),
            "revoked": list(self.revoked),
            "roles": {
                name: role.to_dict()
                for name, role in sorted(self.roles.items())
                if BUILTIN_ROLES.get(name) != role or name not in BUILTIN_ROLES
            },
            "audit": self.audit[-_MAX_AUDIT:],
        }

    def save(self) -> Path:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(
                json.dumps(self.to_dict(), indent=2, sort_keys=True),
                encoding="utf-8",
            )
            temporary.replace(self.path)
        return self.path

    # -- role resolution ---------------------------------------------------

    def role_named(self, name: str) -> Optional[Role]:
        return self.roles.get(str(name or "").strip().lower())

    def role_for(self, subject: str, *, role_hint: str = "") -> Optional[Role]:
        """Resolve *subject* to a role.

        An explicit assignment always wins, so the owner can promote or demote
        a single device without changing the surface that authenticated it.
        Without one, the *role_hint* from that surface applies (a paired device
        is a ``trusted_device``, never the owner), and an unknown subject falls
        back to ``default_role`` — ``restricted_user`` — not to owner.
        """
        who = str(subject or "").strip()
        if not who:
            return None
        assigned = self.assignments.get(who)
        if assigned:
            return self.role_named(assigned)
        hint = str(role_hint or "").strip().lower()
        if hint:
            hinted = self.role_named(hint)
            if hinted is not None:
                return hinted
        return self.role_named(self.default_role)

    def _effective(self, role: Role, seen: Optional[set[str]] = None) -> Role:
        """Merge a role with its ancestors (child wins)."""
        seen = seen or set()
        if not role.extends or role.extends in seen:
            return role
        seen.add(role.name)
        parent = self.role_named(role.extends)
        if parent is None:
            return role
        parent = self._effective(parent, seen)
        allow = tuple(dict.fromkeys(role.allow_tools or parent.allow_tools))
        deny = tuple(dict.fromkeys((*parent.deny_tools, *role.deny_tools)))
        integrations = tuple(dict.fromkeys(role.integrations or parent.integrations))
        return Role(
            name=role.name,
            rank=max(role.rank, parent.rank),
            max_risk=role.max_risk
            if _RISK_ORDER[role.max_risk] >= _RISK_ORDER[parent.max_risk]
            else parent.max_risk,
            extends=role.extends,
            allow_tools=allow,
            deny_tools=deny,
            integrations=integrations,
            can_manage_roles=role.can_manage_roles or parent.can_manage_roles,
            description=role.description,
        )

    # -- mutations ---------------------------------------------------------

    def assign(self, subject: str, role: str) -> Dict[str, Any]:
        who = str(subject or "").strip()
        if not who:
            raise RbacError("A subject is required.")
        spec = self.role_named(role)
        if spec is None:
            raise RbacError(
                f"Unknown role {role!r}. Known roles: " + ", ".join(sorted(self.roles))
            )
        with self._lock:
            self.assignments[who] = spec.name
        self.save()
        return {"subject": who, "role": spec.name}

    def unassign(self, subject: str) -> bool:
        who = str(subject or "").strip()
        with self._lock:
            removed = self.assignments.pop(who, None) is not None
        if removed:
            self.save()
        return removed

    def revoke(self, subject: str) -> Dict[str, Any]:
        who = str(subject or "").strip()
        if not who:
            raise RbacError("A subject is required.")
        with self._lock:
            if who not in self.revoked:
                self.revoked.append(who)
        self.save()
        logger.warning("RBAC access revoked for %s", who)
        return {"subject": who, "revoked": True}

    def restore(self, subject: str) -> bool:
        who = str(subject or "").strip()
        with self._lock:
            removed = who in self.revoked
            self.revoked = [item for item in self.revoked if item != who]
        if removed:
            self.save()
        return removed

    def set_lockdown(self, enabled: bool) -> Dict[str, Any]:
        with self._lock:
            self.locked_down = bool(enabled)
        self.save()
        return {"locked_down": self.locked_down}

    def define_role(
        self,
        name: str,
        *,
        max_risk: str,
        rank: int = 50,
        extends: str = "",
        allow_tools: Iterable[str] = ("*",),
        deny_tools: Iterable[str] = (),
        integrations: Iterable[str] = ("*",),
        description: str = "",
    ) -> Role:
        cleaned = str(name or "").strip().lower()
        if not cleaned or not cleaned.replace("_", "").isalnum():
            raise RbacError("A role name must be lowercase letters, digits or _.")
        if max_risk not in _RISK_ORDER:
            raise RbacError(f"max_risk must be one of {sorted(_RISK_ORDER)}.")
        role = Role(
            name=cleaned,
            rank=int(rank),
            max_risk=max_risk,
            extends=str(extends or ""),
            allow_tools=tuple(allow_tools),
            deny_tools=tuple(deny_tools),
            integrations=tuple(integrations),
            description=str(description),
        )
        with self._lock:
            self.roles[cleaned] = role
        self.save()
        return role

    # -- authorization -----------------------------------------------------

    def authorize(
        self,
        subject: str,
        tool_name: str,
        risk: Any,
        *,
        integration: str = "",
        role_hint: str = "",
    ) -> RbacDecision:
        """Return whether *subject* may use *tool_name* at *risk*.

        *role_hint* is the role the authenticating surface grants; an explicit
        assignment for the subject still takes precedence.
        """
        risk_name = (
            (getattr(risk, "label", None) or getattr(risk, "name", None) or str(risk))
            .lower()
            .replace(" ", "_")
            .replace("-", "_")
        )
        if risk_name not in _RISK_ORDER:
            risk_name = str(getattr(risk, "name", risk)).lower()
        who = str(subject or "").strip()
        decision = self._decide(
            who, str(tool_name or ""), risk_name, integration, role_hint
        )
        self._record(who, tool_name, risk_name, decision)
        return decision

    def _decide(
        self,
        subject: str,
        tool_name: str,
        risk_name: str,
        integration: str,
        role_hint: str = "",
    ) -> RbacDecision:
        if not subject:
            return RbacDecision(False, "", "no authenticated subject", risk_name)
        if subject in self.revoked:
            return RbacDecision(False, "", "subject access revoked", risk_name)
        role = self.role_for(subject, role_hint=role_hint)
        if role is None:
            return RbacDecision(False, "", "no role assigned", risk_name)
        effective = self._effective(role)

        if self.locked_down and not effective.can_manage_roles:
            return RbacDecision(
                False,
                effective.name,
                "emergency lockdown is active",
                risk_name,
            )
        if any(
            fnmatch.fnmatchcase(tool_name, pattern) for pattern in effective.deny_tools
        ):
            return RbacDecision(
                False,
                effective.name,
                f"tool {tool_name!r} is denied for this role",
                risk_name,
            )
        if effective.allow_tools and not any(
            fnmatch.fnmatchcase(tool_name, pattern) for pattern in effective.allow_tools
        ):
            return RbacDecision(
                False,
                effective.name,
                f"tool {tool_name!r} is not allowed for this role",
                risk_name,
            )
        ceiling = _RISK_ORDER.get(effective.max_risk, 0)
        requested = _RISK_ORDER.get(risk_name, _RISK_ORDER["critical"])
        if requested > ceiling:
            return RbacDecision(
                False,
                effective.name,
                f"{risk_name} risk exceeds the {effective.max_risk} ceiling",
                risk_name,
            )
        if integration and "*" not in effective.integrations:
            if integration not in effective.integrations:
                return RbacDecision(
                    False,
                    effective.name,
                    f"integration {integration!r} is not allowed for this role",
                    risk_name,
                )
        return RbacDecision(
            True, effective.name, f"{risk_name} within the role ceiling", risk_name
        )

    def _record(
        self,
        subject: str,
        tool_name: str,
        risk_name: str,
        decision: RbacDecision,
    ) -> None:
        entry = {
            "at": round(time.time(), 3),
            "subject": subject,
            "tool": str(tool_name or ""),
            "risk": risk_name,
            "role": decision.role,
            "allowed": decision.allowed,
            "reason": decision.reason,
        }
        with self._lock:
            self.audit.append(entry)
            if len(self.audit) > _MAX_AUDIT:
                del self.audit[: len(self.audit) - _MAX_AUDIT]
        logger.info(
            "RBAC %s %s for %s (%s)",
            "allow" if decision.allowed else "deny",
            tool_name,
            subject or "(none)",
            decision.reason,
        )

    def can_manage(self, subject: str) -> bool:
        role = self.role_for(subject)
        return bool(role and self._effective(role).can_manage_roles)

    def summary(self) -> Dict[str, Any]:
        return {
            "path": str(self.path),
            "locked_down": self.locked_down,
            "default_role": self.default_role,
            "roles": {
                name: {
                    "max_risk": self._effective(role).max_risk,
                    "rank": self._effective(role).rank,
                    "integrations": list(self._effective(role).integrations),
                }
                for name, role in sorted(self.roles.items())
            },
            "assignments": dict(self.assignments),
            "revoked": list(self.revoked),
            "audit_entries": len(self.audit),
        }

    def history(self, limit: int = 50) -> List[Dict[str, Any]]:
        return list(self.audit[-max(1, min(int(limit), _MAX_AUDIT)) :])


def default_policy_path() -> Path:
    from openjarvis.core.paths import get_config_dir

    return get_config_dir() / "nico_rbac.json"


def policy_path(config: Any = None) -> Path:
    nico = getattr(config, "nico", None)
    configured = str(getattr(nico, "rbac_file", "") or "")
    return Path(configured).expanduser() if configured else default_policy_path()


def load_policy(config: Any = None) -> RbacPolicy:
    """Load the policy, assigning the configured user as owner by default."""
    nico = getattr(config, "nico", None)
    owner = str(getattr(nico, "user_id", "") or "")
    return RbacPolicy.load(policy_path(config), default_subject=owner)


def rbac_enforced(config: Any = None) -> bool:
    """Return whether role ceilings are enforced for *config*.

    Either the explicit ``nico.rbac_enforce`` switch or a security profile
    that includes RBAC (``supervised``, ``restricted``) turns enforcement on,
    so the profile and the installer/health checks agree on one answer.
    """
    nico = getattr(config, "nico", None)
    if bool(getattr(nico, "rbac_enforce", False)):
        return True
    profile = str(getattr(getattr(config, "security", None), "profile", "") or "")
    from openjarvis.core.config import RBAC_PROFILES

    return profile.strip().lower() in RBAC_PROFILES


def rbac_from_config(config: Any = None) -> Optional[RbacPolicy]:
    """Return a policy only when RBAC enforcement is enabled."""
    if config is None:
        try:
            from openjarvis.core.config import load_config

            config = load_config()
        except Exception:
            return None
    if not rbac_enforced(config):
        return None
    return load_policy(config)


__all__ = [
    "BUILTIN_ROLES",
    "RbacDecision",
    "RbacError",
    "RbacPolicy",
    "Role",
    "current_subject",
    "default_policy_path",
    "load_policy",
    "policy_path",
    "rbac_enforced",
    "rbac_from_config",
]
