"""Universal permission and action gateway.

Every tool dispatch in the assistant passes through this module before a tool
body executes. The gateway is deliberately independent of any single agent: a
process-wide default gateway is installed once (by the NICO profile or by a
caller) and every :class:`~openjarvis.tools._stubs.ToolExecutor` picks it up,
including executors created lazily inside agent ``run()`` methods.

Design invariants
-----------------
* **Fail closed.** Any unexpected error while classifying, persisting or
  auditing a decision results in a denial. There is no code path where an
  exception turns into an allow.
* **Silence is not approval.** A high-risk action that was never explicitly
  approved is denied. Pending requests expire; expired, denied, consumed and
  revoked approvals never authorize anything.
* **Single use.** An approval authorizes one matching execution and is then
  consumed, so a replayed tool call cannot ride on an old approval.
* **Auditable.** Every allow/deny/approval decision is written to the existing
  :class:`~openjarvis.security.audit.AuditLogger` Merkle-chained audit log.
* **Risk tiers.** ``read-only`` < ``low`` < ``medium`` < ``high`` <
  ``critical``. ``medium`` and above require explicit approval by default;
  ``critical`` additionally requires the out-of-band confirmation code that is
  shown when the request is created.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from enum import IntEnum
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Risk model
# ---------------------------------------------------------------------------


class RiskLevel(IntEnum):
    """Ordered risk tiers used by the permission gateway."""

    READ_ONLY = 1
    LOW = 2
    MEDIUM = 3
    HIGH = 4
    CRITICAL = 5

    @property
    def label(self) -> str:
        return self.name.lower().replace("_", "-")

    @classmethod
    def parse(cls, value: Any, default: "RiskLevel" = None) -> "RiskLevel":
        """Parse a config value such as ``"low"`` or ``RiskLevel.HIGH``."""
        fallback = default if default is not None else cls.LOW
        if isinstance(value, cls):
            return value
        text = str(value or "").strip().lower()
        text = text.replace("-", "_").replace(" ", "_")
        aliases = {
            "readonly": cls.READ_ONLY,
            "read": cls.READ_ONLY,
            "none": cls.READ_ONLY,
            "off": cls.READ_ONLY,
        }
        if text in aliases:
            return aliases[text]
        try:
            return cls[text.upper()]
        except KeyError:
            logger.warning("Unknown risk level %r; falling back to %s", value, fallback)
            return fallback


# Capability floor for a tool that declares no capability of its own.
CAPABILITY_RISK: Dict[str, RiskLevel] = {
    "file:read": RiskLevel.READ_ONLY,
    "memory:read": RiskLevel.READ_ONLY,
    "network:fetch": RiskLevel.LOW,
    "memory:write": RiskLevel.LOW,
    "desktop:read": RiskLevel.READ_ONLY,
    "desktop:control": RiskLevel.MEDIUM,
    # Synthetic keyboard/mouse events can drive any foreground application.
    "desktop:input": RiskLevel.HIGH,
    "filesystem:read": RiskLevel.READ_ONLY,
    "filesystem:write": RiskLevel.MEDIUM,
    "screen:capture": RiskLevel.MEDIUM,
    "tool:invoke": RiskLevel.MEDIUM,
    "file:write": RiskLevel.MEDIUM,
    "schedule:create": RiskLevel.MEDIUM,
    "channel:send": RiskLevel.HIGH,
    "code:execute": RiskLevel.HIGH,
    "system:admin": RiskLevel.CRITICAL,
}

# Per-tool overrides. These are the concrete risk tiers for the in-tree tools
# NICO exposes; they take precedence over the capability-derived tier.
TOOL_RISK: Dict[str, RiskLevel] = {
    "apply_patch": RiskLevel.MEDIUM,
    "agent_kill": RiskLevel.HIGH,
    "agent_send": RiskLevel.HIGH,
    "agent_spawn": RiskLevel.HIGH,
    "audio_transcribe": RiskLevel.LOW,
    # Reading a page's accessibility tree is a read of untrusted content.
    "browser_axtree": RiskLevel.READ_ONLY,
    "browser_click": RiskLevel.MEDIUM,
    # A download writes a file into an approved directory.
    "browser_download": RiskLevel.MEDIUM,
    "browser_extract": RiskLevel.LOW,
    "browser_navigate": RiskLevel.LOW,
    # A screenshot writes a file. It is not read-only even though the page
    # contents are only being read.
    "browser_screenshot": RiskLevel.MEDIUM,
    "browser_type": RiskLevel.MEDIUM,
    # Uploading sends a local file to a third party.
    "browser_upload": RiskLevel.HIGH,
    "calculator": RiskLevel.READ_ONLY,
    "calendar_search": RiskLevel.READ_ONLY,
    "calendar_upcoming": RiskLevel.READ_ONLY,
    "cancel_scheduled_task": RiskLevel.MEDIUM,
    # Listing channels and reading a bridge's state only report configuration.
    "channel_list": RiskLevel.READ_ONLY,
    "channel_send": RiskLevel.HIGH,
    "channel_status": RiskLevel.READ_ONLY,
    # Reads the remembered permission decision for a pattern.
    "check_permission": RiskLevel.READ_ONLY,
    "code_interpreter": RiskLevel.HIGH,
    "code_interpreter_docker": RiskLevel.CRITICAL,
    "db_query": RiskLevel.MEDIUM,
    "desktop_apps": RiskLevel.READ_ONLY,
    "desktop_clipboard": RiskLevel.MEDIUM,
    # Reading a window's control tree reports untrusted on-screen text, but it
    # observes only: nothing is clicked, typed or focused.
    "desktop_elements": RiskLevel.READ_ONLY,
    "desktop_file_manage": RiskLevel.HIGH,
    "desktop_file_read": RiskLevel.READ_ONLY,
    "desktop_file_search": RiskLevel.READ_ONLY,
    "desktop_keys": RiskLevel.HIGH,
    "desktop_launch": RiskLevel.HIGH,
    "desktop_mouse": RiskLevel.HIGH,
    "desktop_open": RiskLevel.MEDIUM,
    "desktop_process_stop": RiskLevel.HIGH,
    "desktop_processes": RiskLevel.READ_ONLY,
    "desktop_screen": RiskLevel.MEDIUM,
    "desktop_system": RiskLevel.READ_ONLY,
    "desktop_type": RiskLevel.HIGH,
    "desktop_window": RiskLevel.MEDIUM,
    "desktop_windows": RiskLevel.READ_ONLY,
    "digest_collect": RiskLevel.LOW,
    "docker_shell_exec": RiskLevel.CRITICAL,
    "execute_pending_actions": RiskLevel.HIGH,
    "file_read": RiskLevel.READ_ONLY,
    "file_write": RiskLevel.MEDIUM,
    # Public FX/macro series; no account and no writes.
    "fx_macro_data": RiskLevel.LOW,
    "get_pending_actions": RiskLevel.LOW,
    "get_weather": RiskLevel.LOW,
    "git_commit": RiskLevel.MEDIUM,
    "git_diff": RiskLevel.READ_ONLY,
    "git_log": RiskLevel.READ_ONLY,
    "git_status": RiskLevel.READ_ONLY,
    "github_add_labels": RiskLevel.MEDIUM,
    "github_branches": RiskLevel.READ_ONLY,
    "github_close_pull_request": RiskLevel.MEDIUM,
    "github_comment": RiskLevel.MEDIUM,
    "github_commit_files": RiskLevel.HIGH,
    "github_create_branch": RiskLevel.MEDIUM,
    "github_create_issue": RiskLevel.MEDIUM,
    "github_create_pull_request": RiskLevel.HIGH,
    "github_create_repository": RiskLevel.HIGH,
    "github_delete_branch": RiskLevel.CRITICAL,
    "github_get_issue": RiskLevel.READ_ONLY,
    "github_get_pull_request": RiskLevel.READ_ONLY,
    "github_list_commits": RiskLevel.READ_ONLY,
    "github_list_issues": RiskLevel.READ_ONLY,
    "github_list_pull_requests": RiskLevel.READ_ONLY,
    "github_list_repositories": RiskLevel.READ_ONLY,
    # Merging changes the base branch and cannot be undone by NICO.
    "github_merge_pull_request": RiskLevel.HIGH,
    "github_pull_request_files": RiskLevel.READ_ONLY,
    "github_put_file": RiskLevel.HIGH,
    "github_repository": RiskLevel.READ_ONLY,
    "github_review_pull_request": RiskLevel.MEDIUM,
    "github_search_issues": RiskLevel.READ_ONLY,
    "github_set_issue_state": RiskLevel.MEDIUM,
    "google_calendar_availability": RiskLevel.READ_ONLY,
    # Creating, editing or cancelling an event notifies attendees.
    "google_calendar_create": RiskLevel.HIGH,
    "google_calendar_delete": RiskLevel.HIGH,
    "google_calendar_respond": RiskLevel.MEDIUM,
    "google_calendar_search": RiskLevel.READ_ONLY,
    "google_calendar_update": RiskLevel.HIGH,
    "google_calendar_upcoming": RiskLevel.READ_ONLY,
    "google_drive_folder": RiskLevel.MEDIUM,
    "google_drive_move": RiskLevel.MEDIUM,
    "google_drive_read": RiskLevel.READ_ONLY,
    "google_drive_rename": RiskLevel.MEDIUM,
    "google_drive_search": RiskLevel.READ_ONLY,
    "google_drive_trash": RiskLevel.HIGH,
    "google_drive_upload": RiskLevel.HIGH,
    "google_gmail_archive": RiskLevel.MEDIUM,
    "google_gmail_draft": RiskLevel.MEDIUM,
    "google_gmail_forward": RiskLevel.HIGH,
    "google_gmail_label": RiskLevel.MEDIUM,
    "google_gmail_labels": RiskLevel.READ_ONLY,
    # Sending mail is irreversible and reaches third parties.
    "google_gmail_reply": RiskLevel.HIGH,
    "google_gmail_search": RiskLevel.READ_ONLY,
    "google_gmail_send": RiskLevel.HIGH,
    "google_gmail_trash": RiskLevel.HIGH,
    "google_tasks_create": RiskLevel.MEDIUM,
    "google_tasks_delete": RiskLevel.HIGH,
    "google_tasks_list": RiskLevel.READ_ONLY,
    "google_tasks_lists": RiskLevel.READ_ONLY,
    "google_tasks_update": RiskLevel.MEDIUM,
    "home_assistant_control": RiskLevel.MEDIUM,
    "home_assistant_automations": RiskLevel.READ_ONLY,
    "home_assistant_save_automation": RiskLevel.HIGH,
    "home_assistant_delete_automation": RiskLevel.CRITICAL,
    # Unlocking a door or disarming an alarm is physical access.
    "home_assistant_lock": RiskLevel.HIGH,
    "home_assistant_status": RiskLevel.READ_ONLY,
    "http_request": RiskLevel.LOW,
    "image_generate": RiskLevel.MEDIUM,
    "kg_add_entity": RiskLevel.LOW,
    "kg_add_relation": RiskLevel.LOW,
    "kg_neighbors": RiskLevel.READ_ONLY,
    "kg_query": RiskLevel.READ_ONLY,
    "knowledge_search": RiskLevel.READ_ONLY,
    "knowledge_sql": RiskLevel.READ_ONLY,
    "llm": RiskLevel.LOW,
    # Reads local files and writes their chunks into the memory store.
    "memory_index": RiskLevel.MEDIUM,
    "memory_manage": RiskLevel.LOW,
    "memory_retrieve": RiskLevel.READ_ONLY,
    "memory_search": RiskLevel.READ_ONLY,
    "memory_store": RiskLevel.LOW,
    "model_pull": RiskLevel.HIGH,
    "model_switch": RiskLevel.MEDIUM,
    "model_unload": RiskLevel.LOW,
    "pdf_extract": RiskLevel.READ_ONLY,
    "queue_action": RiskLevel.LOW,
    # Records an approval/denial and may persist a standing permission rule.
    "record_decision": RiskLevel.MEDIUM,
    "repl": RiskLevel.HIGH,
    "retrieval": RiskLevel.READ_ONLY,
    "scan_chunks": RiskLevel.READ_ONLY,
    "schedule_task": RiskLevel.MEDIUM,
    "shell_exec": RiskLevel.HIGH,
    "shopping_product": RiskLevel.READ_ONLY,
    "shopping_cart_plan": RiskLevel.LOW,
    "shopping_search": RiskLevel.READ_ONLY,
    "shopping_watch_add": RiskLevel.LOW,
    "shopping_watch_check": RiskLevel.LOW,
    "shopping_watch_remove": RiskLevel.LOW,
    "shopping_watches": RiskLevel.READ_ONLY,
    "skill_manage": RiskLevel.MEDIUM,
    "text_to_speech": RiskLevel.LOW,
    "think": RiskLevel.READ_ONLY,
    "user_profile_manage": RiskLevel.MEDIUM,
    "web_search": RiskLevel.LOW,
    "whatsapp_send": RiskLevel.HIGH,
    "whatsapp_status": RiskLevel.READ_ONLY,
}

UNKNOWN_TOOL_RISK = RiskLevel.MEDIUM

# Argument content that always escalates to critical, regardless of tool.
_DESTRUCTIVE_COMMAND_PATTERNS: Tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"\brm\s+-[a-z]*[rf]",
        r"\bdel\s+/[sqf]",
        r"\brmdir\s+/s",
        r"\brd\s+/s",
        r"\bclear-disk\b",
        r"\bformat-volume\b",
        r"\binitialize-disk\b",
        r"\bremove-partition\b",
        r"\bstop-computer\b",
        r"\brestart-computer\b",
        r"\bset-mppreference\b",
        r"\badd-mppreference\b",
        r"\bwmic\b[^\n]*\bdelete\b",
        r"\bsc\s+delete\b",
        r"\bformat\s+[a-z]:",
        r"\bmkfs(\.\w+)?\b",
        r"\bdiskpart\b",
        r"\bcipher\s+/w",
        r"\bvssadmin\b",
        r"\bremove-item\b[^\n]*-recurse",
        r"\breg\s+delete\b",
        r"\bshutdown\b",
        r"\breboot\b",
        r"\btaskkill\b[^\n]*/f",
        r"\bdd\s+if=",
        r">\s*/dev/sd",
        r"\bnet\s+user\b[^\n]*/delete",
        r"os\.remove\(|shutil\.rmtree\(",
        r"\bpowershell[^\n]*-(enc|encodedcommand|force)",
    )
)

#: Argument names whose values must never reach an approval preview, an
#: audit row or a persisted request. Matched case-insensitively.
_SENSITIVE_PARAM_KEYS = frozenset(
    {
        "password",
        "passwd",
        "secret",
        "client_secret",
        "token",
        "access_token",
        "refresh_token",
        "api_key",
        "apikey",
        "authorization",
        "credential",
        "credentials",
        "private_key",
    }
)


_EXEC_PARAM_KEYS = (
    "command",
    "cmd",
    "script",
    "code",
    "shell",
    "powershell",
    "payload",
)

# Filesystem locations that must never be written without critical approval.
_PROTECTED_PATH_PATTERNS: Tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"^c:\\windows(\\|$)",
        r"^c:\\program files",
        r"^/etc/(passwd|shadow|sudoers)",
        r"^/boot/",
        r"^/dev/",
        r"[/\\]\.ssh[/\\]",
        r"[/\\]\.gnupg[/\\]",
        r"[/\\]\.openjarvis(?:[/\\]|$)",
    )
)

# Tools whose arguments carry executable content.
_EXECUTION_TOOLS = frozenset(
    {
        "shell_exec",
        "docker_shell_exec",
        "code_interpreter",
        "code_interpreter_docker",
        "repl",
        "execute_pending_actions",
    }
)

_EXECUTION_CAPABILITIES = frozenset({"code:execute", "system:admin"})


def _iter_strings(value: Any, depth: int = 0) -> Iterable[str]:
    """Yield every string contained in a (possibly nested) argument value."""
    if depth > 6:
        return
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _iter_strings(item, depth + 1)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            yield from _iter_strings(item, depth + 1)


def _redact_params(value: Any, depth: int = 0) -> Any:
    """Return *value* with credential-bearing fields replaced."""
    if depth > 6:
        return value
    if isinstance(value, dict):
        return {
            key: (
                "[REDACTED]"
                if str(key).strip().lower() in _SENSITIVE_PARAM_KEYS
                else _redact_params(item, depth + 1)
            )
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact_params(item, depth + 1) for item in value]
    return value


def _canonical_params(params: Dict[str, Any]) -> str:
    """Serialise arguments deterministically for fingerprinting."""
    try:
        return json.dumps(params, sort_keys=True, default=str, ensure_ascii=False)
    except (TypeError, ValueError):
        return repr(sorted((str(k), str(v)) for k, v in params.items()))


@dataclass(slots=True)
class ActionRequest:
    """One sensitive action that must be authorized before it executes."""

    tool_name: str
    params: Dict[str, Any] = field(default_factory=dict)
    agent_id: str = ""
    capabilities: Tuple[str, ...] = ()
    description: str = ""

    def fingerprint(self) -> str:
        payload = "|".join(
            (
                self.tool_name,
                self.agent_id,
                _canonical_params(self.params),
            )
        )
        return hashlib.sha256(payload.encode("utf-8", "replace")).hexdigest()[:32]


def classify_risk(request: ActionRequest) -> RiskLevel:
    """Return the risk tier of *request*.

    Tool-name overrides win; otherwise the highest risk of the declared
    capabilities applies. Destructive command content and writes to protected
    system paths escalate to ``critical`` regardless of the tool tier.
    """
    risk = TOOL_RISK.get(request.tool_name)
    if risk is None:
        for capability in request.capabilities:
            capability_risk = CAPABILITY_RISK.get(str(capability))
            if capability_risk is not None and (risk is None or capability_risk > risk):
                risk = capability_risk
    if risk is None:
        risk = UNKNOWN_TOOL_RISK

    executes_code = request.tool_name in _EXECUTION_TOOLS or any(
        str(capability) in _EXECUTION_CAPABILITIES
        for capability in request.capabilities
    )
    if executes_code:
        for key in _EXEC_PARAM_KEYS:
            value = request.params.get(key)
            if value is None:
                continue
            for text in _iter_strings(value):
                for pattern in _DESTRUCTIVE_COMMAND_PATTERNS:
                    if pattern.search(text):
                        return RiskLevel.CRITICAL

    if risk >= RiskLevel.MEDIUM:
        for value in request.params.values():
            for text in _iter_strings(value):
                normalised = text.strip().lower().replace("/", "\\")
                for pattern in _PROTECTED_PATH_PATTERNS:
                    if pattern.search(normalised):
                        return RiskLevel.CRITICAL

    return risk


# ---------------------------------------------------------------------------
# Decision / approval data
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class Decision:
    """Outcome of an authorization check."""

    allowed: bool
    risk: RiskLevel
    reason: str
    requires_approval: bool = False
    approval_id: str = ""
    confirmation_code: str = ""
    tool_name: str = ""

    def describe(self) -> str:
        if self.allowed:
            return f"allowed ({self.risk.label})"
        if self.requires_approval:
            hint = f" Approve with `permissions approve {self.approval_id}`"
            if self.confirmation_code:
                hint += f" and confirmation code {self.confirmation_code}"
            return (
                f"Action '{self.tool_name}' requires explicit approval"
                f" ({self.risk.label}).{hint}."
            )
        return f"Action '{self.tool_name}' denied ({self.risk.label}): {self.reason}"


@dataclass(slots=True)
class ApprovalRecord:
    """A persisted approval request."""

    id: str
    fingerprint: str
    tool: str
    agent_id: str
    params_preview: str
    risk: RiskLevel
    status: str
    created_at: float
    expires_at: float
    confirmation_code: str
    decided_at: Optional[float] = None
    decided_by: str = ""
    consumed: bool = False
    remember: bool = False

    @property
    def expired(self) -> bool:
        return time.time() > self.expires_at


STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
STATUS_DENIED = "denied"
STATUS_EXPIRED = "expired"
STATUS_CONSUMED = "consumed"


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


class GatewayStore:
    """SQLite persistence for approval requests, standing rules and revocations.

    A store that cannot be opened raises: a governance subsystem that silently
    degrades to "no records" would also silently degrade to "no approvals".
    """

    def __init__(self, db_path: Optional[str] = None) -> None:
        if not db_path:
            from openjarvis.core.paths import get_config_dir

            db_path = str(get_config_dir() / "approvals_gateway.db")
        self._db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False, timeout=30.0)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout = 30000")
        self._create_schema()

    def _create_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS approval_requests (
                    id TEXT PRIMARY KEY,
                    fingerprint TEXT NOT NULL,
                    tool TEXT NOT NULL,
                    agent_id TEXT NOT NULL DEFAULT '',
                    params_preview TEXT NOT NULL DEFAULT '',
                    risk INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    decided_at REAL,
                    decided_by TEXT NOT NULL DEFAULT '',
                    confirmation_code TEXT NOT NULL DEFAULT '',
                    consumed INTEGER NOT NULL DEFAULT 0,
                    remember INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_approval_fingerprint
                    ON approval_requests (fingerprint, status);

                CREATE TABLE IF NOT EXISTS gateway_rules (
                    scope TEXT PRIMARY KEY,
                    decision TEXT NOT NULL,
                    updated_at REAL NOT NULL,
                    notes TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS revocations (
                    scope TEXT PRIMARY KEY,
                    revoked_at REAL NOT NULL,
                    reason TEXT NOT NULL DEFAULT ''
                );
                """
            )
            self._conn.commit()

    # -- requests ----------------------------------------------------------

    def create_request(
        self,
        *,
        fingerprint: str,
        tool: str,
        agent_id: str,
        params_preview: str,
        risk: RiskLevel,
        ttl_seconds: float,
    ) -> ApprovalRecord:
        now = time.time()
        record = ApprovalRecord(
            id=uuid.uuid4().hex[:12],
            fingerprint=fingerprint,
            tool=tool,
            agent_id=agent_id,
            params_preview=params_preview,
            risk=risk,
            status=STATUS_PENDING,
            created_at=now,
            expires_at=now + max(float(ttl_seconds), 1.0),
            confirmation_code=uuid.uuid4().hex[:8],
        )
        with self._lock:
            # Replace any still-pending duplicate for the same intent so a
            # retrying agent cannot accumulate endless approval prompts.
            self._conn.execute(
                "UPDATE approval_requests SET status = ?"
                " WHERE fingerprint = ? AND agent_id = ? AND status = ?",
                (STATUS_EXPIRED, fingerprint, agent_id, STATUS_PENDING),
            )
            self._conn.execute(
                "INSERT INTO approval_requests (id, fingerprint, tool, agent_id,"
                " params_preview, risk, status, created_at, expires_at,"
                " confirmation_code, consumed, remember)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0)",
                (
                    record.id,
                    record.fingerprint,
                    record.tool,
                    record.agent_id,
                    record.params_preview,
                    int(record.risk),
                    record.status,
                    record.created_at,
                    record.expires_at,
                    record.confirmation_code,
                ),
            )
            self._conn.commit()
        return record

    def get(self, approval_id: str) -> Optional[ApprovalRecord]:
        with self._lock:
            row = self._conn.execute(
                "SELECT id, fingerprint, tool, agent_id, params_preview, risk,"
                " status, created_at, expires_at, decided_at, decided_by,"
                " confirmation_code, consumed, remember"
                " FROM approval_requests WHERE id = ?",
                (approval_id,),
            ).fetchone()
        return self._row_to_record(row) if row else None

    def consume_matching(
        self, fingerprint: str, agent_id: str
    ) -> Optional[ApprovalRecord]:
        """Consume one approved, unexpired, unconsumed request for this intent."""
        now = time.time()
        with self._lock:
            self._expire_locked(now)
            row = self._conn.execute(
                "SELECT id, fingerprint, tool, agent_id, params_preview, risk,"
                " status, created_at, expires_at, decided_at, decided_by,"
                " confirmation_code, consumed, remember"
                " FROM approval_requests"
                " WHERE fingerprint = ? AND agent_id = ? AND status = ?"
                "   AND consumed = 0 AND expires_at > ?"
                " ORDER BY decided_at ASC LIMIT 1",
                (fingerprint, agent_id, STATUS_APPROVED, now),
            ).fetchone()
            if row is None:
                return None
            record = self._row_to_record(row)
            self._conn.execute(
                "UPDATE approval_requests SET status = ?, consumed = 1 WHERE id = ?",
                (STATUS_CONSUMED, record.id),
            )
            self._conn.commit()
        record.status = STATUS_CONSUMED
        record.consumed = True
        return record

    def decide(
        self,
        approval_id: str,
        *,
        approve: bool,
        decided_by: str = "local-user",
        confirmation: str = "",
        remember: bool = False,
        now: Optional[float] = None,
    ) -> ApprovalRecord:
        """Record a decision. Raises ValueError when the decision is invalid."""
        moment = time.time() if now is None else now
        with self._lock:
            record = self.get(approval_id)
            if record is None:
                raise ValueError(f"Unknown approval request: {approval_id}")
            if record.status != STATUS_PENDING:
                raise ValueError(
                    f"Approval request {approval_id} is already {record.status}"
                )
            if moment > record.expires_at:
                self._conn.execute(
                    "UPDATE approval_requests SET status = ? WHERE id = ?",
                    (STATUS_EXPIRED, approval_id),
                )
                self._conn.commit()
                raise ValueError(f"Approval request {approval_id} has expired")
            if approve and record.risk >= RiskLevel.CRITICAL:
                supplied = (confirmation or "").strip()
                if supplied != record.confirmation_code:
                    raise ValueError(
                        "Critical actions require the confirmation code shown"
                        " when the approval was requested"
                    )
            self._conn.execute(
                "UPDATE approval_requests SET status = ?, decided_at = ?,"
                " decided_by = ?, remember = ? WHERE id = ?",
                (
                    STATUS_APPROVED if approve else STATUS_DENIED,
                    moment,
                    decided_by,
                    1 if remember else 0,
                    approval_id,
                ),
            )
            self._conn.commit()
            record.status = STATUS_APPROVED if approve else STATUS_DENIED
            record.decided_at = moment
            record.decided_by = decided_by
            record.remember = remember
        return record

    def expire_stale(self, now: Optional[float] = None) -> int:
        with self._lock:
            return self._expire_locked(time.time() if now is None else now)

    def _expire_locked(self, now: float) -> int:
        cursor = self._conn.execute(
            "UPDATE approval_requests SET status = ?"
            " WHERE status = ? AND expires_at <= ?",
            (STATUS_EXPIRED, STATUS_PENDING, now),
        )
        self._conn.commit()
        return cursor.rowcount

    def list_pending(self, now: Optional[float] = None) -> List[ApprovalRecord]:
        with self._lock:
            self._expire_locked(time.time() if now is None else now)
            rows = self._conn.execute(
                "SELECT id, fingerprint, tool, agent_id, params_preview, risk,"
                " status, created_at, expires_at, decided_at, decided_by,"
                " confirmation_code, consumed, remember"
                " FROM approval_requests WHERE status = ? ORDER BY created_at",
                (STATUS_PENDING,),
            ).fetchall()
        return [self._row_to_record(row) for row in rows]

    def list_recent(self, limit: int = 20) -> List[ApprovalRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, fingerprint, tool, agent_id, params_preview, risk,"
                " status, created_at, expires_at, decided_at, decided_by,"
                " confirmation_code, consumed, remember"
                " FROM approval_requests ORDER BY created_at DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [self._row_to_record(row) for row in rows]

    # -- standing rules ----------------------------------------------------

    def set_rule(self, scope: str, decision: str, notes: str = "") -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO gateway_rules (scope, decision, updated_at, notes)"
                " VALUES (?, ?, ?, ?)"
                " ON CONFLICT(scope) DO UPDATE SET decision = excluded.decision,"
                " updated_at = excluded.updated_at, notes = excluded.notes",
                (scope, decision, time.time(), notes),
            )
            self._conn.commit()

    def get_rule(self, scope: str) -> Optional[str]:
        with self._lock:
            row = self._conn.execute(
                "SELECT decision FROM gateway_rules WHERE scope = ?", (scope,)
            ).fetchone()
        return row[0] if row else None

    def clear_rule(self, scope: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM gateway_rules WHERE scope = ?", (scope,))
            self._conn.commit()

    def list_rules(self) -> List[Tuple[str, str]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT scope, decision FROM gateway_rules ORDER BY scope"
            ).fetchall()
        return [(row[0], row[1]) for row in rows]

    # -- revocations -------------------------------------------------------

    def revoke(self, scope: str, reason: str = "") -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO revocations (scope, revoked_at, reason)"
                " VALUES (?, ?, ?)",
                (scope, time.time(), reason),
            )
            self._conn.commit()

    def unrevoke(self, scope: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM revocations WHERE scope = ?", (scope,))
            self._conn.commit()

    def is_revoked(self, *scopes: str) -> bool:
        if not scopes:
            return False
        placeholders = ",".join("?" for _ in scopes)
        with self._lock:
            row = self._conn.execute(
                f"SELECT 1 FROM revocations WHERE scope IN ({placeholders}) LIMIT 1",
                tuple(scopes),
            ).fetchone()
        return row is not None

    def list_revocations(self) -> List[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT scope FROM revocations ORDER BY revoked_at"
            ).fetchall()
        return [row[0] for row in rows]

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @staticmethod
    def _row_to_record(row: Tuple[Any, ...]) -> ApprovalRecord:
        (
            approval_id,
            fingerprint,
            tool,
            agent_id,
            params_preview,
            risk,
            status,
            created_at,
            expires_at,
            decided_at,
            decided_by,
            confirmation_code,
            consumed,
            remember,
        ) = row
        return ApprovalRecord(
            id=approval_id,
            fingerprint=fingerprint,
            tool=tool,
            agent_id=agent_id,
            params_preview=params_preview,
            risk=RiskLevel(int(risk)),
            status=status,
            created_at=float(created_at),
            expires_at=float(expires_at),
            confirmation_code=confirmation_code or "",
            decided_at=decided_at,
            decided_by=decided_by or "",
            consumed=bool(consumed),
            remember=bool(remember),
        )


# ---------------------------------------------------------------------------
# Gateway
# ---------------------------------------------------------------------------


class PermissionGateway:
    """Central authorization point for tools and agent actions."""

    def __init__(
        self,
        *,
        db_path: Optional[str] = None,
        auto_approve_max_risk: RiskLevel = RiskLevel.LOW,
        approval_ttl_seconds: float = 900.0,
        audit_logger: Any = None,
        bus: Any = None,
        store: Optional[GatewayStore] = None,
        clock: Callable[[], float] = time.time,
        rbac: Any = None,
        local_subject: str = "",
    ) -> None:
        self._store = store or GatewayStore(db_path)
        # Role policy is enforced before approval when it is configured. A
        # permitted role still needs approval for a high-risk action.
        self._rbac = rbac
        # The principal a local call runs as when no caller supplies one.
        # Remote surfaces set ``current_subject`` explicitly, so they are
        # still checked against their own role; a bare CLI invocation is the
        # owner's own process and must not be locked out by RBAC.
        self._local_subject = str(local_subject or "")
        self._auto_approve_max = RiskLevel.parse(
            auto_approve_max_risk, default=RiskLevel.LOW
        )
        self._ttl = float(approval_ttl_seconds)
        self._audit = audit_logger
        self._bus = bus
        self._clock = clock

    # -- properties --------------------------------------------------------

    @property
    def store(self) -> GatewayStore:
        return self._store

    @property
    def auto_approve_max_risk(self) -> RiskLevel:
        return self._auto_approve_max

    # -- authorization -----------------------------------------------------

    def authorize_tool_call(
        self,
        tool_name: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        agent_id: str = "",
        spec: Any = None,
        interactive_approver: Optional[Callable[[str], bool]] = None,
        subject: str = "",
    ) -> Decision:
        """Authorize one tool dispatch.

        Never raises: any internal failure is reported as a denial.
        """
        capabilities: Tuple[str, ...] = ()
        if spec is not None:
            declared = getattr(spec, "required_capabilities", None) or []
            capabilities = tuple(str(capability) for capability in declared)
        request = ActionRequest(
            tool_name=str(tool_name),
            params=dict(params or {}),
            agent_id=str(agent_id or ""),
            capabilities=capabilities,
        )
        return self.authorize(
            request,
            interactive_approver=interactive_approver,
            subject=subject,
        )

    def authorize(
        self,
        request: ActionRequest,
        *,
        interactive_approver: Optional[Callable[[str], bool]] = None,
        subject: str = "",
    ) -> Decision:
        try:
            return self._authorize(request, interactive_approver, subject)
        except Exception as exc:  # pragma: no cover - defensive, fail closed
            logger.error("Permission gateway failure: %s", exc, exc_info=True)
            return Decision(
                allowed=False,
                risk=RiskLevel.CRITICAL,
                reason=f"permission gateway failure (fail closed): {exc}",
                tool_name=request.tool_name,
            )

    def _authorize(
        self,
        request: ActionRequest,
        interactive_approver: Optional[Callable[[str], bool]],
        subject: str = "",
    ) -> Decision:
        risk = classify_risk(request)
        if self._rbac is not None:
            from openjarvis.nico.rbac import current_subject
            from openjarvis.security.actor import current_actor

            # `current_subject` is a ContextVar; calling it raised TypeError and
            # the fail-closed handler denied every RBAC-governed action.
            actor = current_actor()
            # An authenticated actor outranks the tool's own agent id: the
            # surface that sent the request decides what it may do, so a phone
            # turn cannot borrow the agent's role and cannot fall through to
            # the local owner's subject.
            who = str(
                subject
                or (actor.subject if actor is not None else "")
                or request.agent_id
                or current_subject.get()
                or self._local_subject
                or ""
            )
            # The role a surface grants applies unless the policy assigns this
            # subject one explicitly, which `role_for` already prefers.
            role_hint = ""
            if actor is not None and (not subject or subject == actor.subject):
                role_hint = actor.role
            if role_hint:
                role_decision = self._rbac.authorize(
                    who, request.tool_name, risk, role_hint=role_hint
                )
            else:
                role_decision = self._rbac.authorize(who, request.tool_name, risk)
            if not role_decision.allowed:
                return self._deny(
                    request,
                    risk,
                    f"RBAC: {role_decision.describe()}",
                )
        fingerprint = request.fingerprint()
        scopes = (
            f"tool:{request.tool_name}",
            f"agent:{request.agent_id}" if request.agent_id else "",
        )
        if self._store.is_revoked(*[scope for scope in scopes if scope]):
            return self._deny(
                request,
                risk,
                "permission revoked for this tool or agent",
            )

        if risk <= self._auto_approve_max:
            self._audit_decision(request, risk, "allow", "within auto-approve tier")
            return Decision(
                allowed=True,
                risk=risk,
                reason="within auto-approve tier",
                tool_name=request.tool_name,
            )

        rule = self._store.get_rule(f"intent:{fingerprint}") or self._store.get_rule(
            f"tool:{request.tool_name}"
        )
        if rule == "deny":
            return self._deny(request, risk, "standing denial recorded for this action")
        if rule == "allow" and risk < RiskLevel.HIGH:
            self._audit_decision(request, risk, "allow", "standing approval")
            return Decision(
                allowed=True,
                risk=risk,
                reason="standing approval",
                tool_name=request.tool_name,
            )

        approved = self._store.consume_matching(fingerprint, request.agent_id)
        if approved is not None and approved.id:
            self._audit_decision(
                request, risk, "allow", f"approval {approved.id} consumed"
            )
            return Decision(
                allowed=True,
                risk=risk,
                reason=f"approval {approved.id}",
                approval_id=approved.id,
                tool_name=request.tool_name,
            )

        # Critical actions never accept an in-band "yes"; they require the
        # out-of-band confirmation code, so no interactive shortcut exists.
        if interactive_approver is not None and risk < RiskLevel.CRITICAL:
            prompt = (
                f"NICO needs approval for '{request.tool_name}'"
                f" ({risk.label} risk): {self._preview(request)}"
            )
            try:
                granted = bool(interactive_approver(prompt))
            except Exception:
                granted = False
            if granted:
                self._audit_decision(request, risk, "allow", "interactive approval")
                return Decision(
                    allowed=True,
                    risk=risk,
                    reason="approved interactively",
                    tool_name=request.tool_name,
                )
            return self._deny(request, risk, "declined by user")

        record = self._store.create_request(
            fingerprint=fingerprint,
            tool=request.tool_name,
            agent_id=request.agent_id,
            params_preview=self._preview(request),
            risk=risk,
            ttl_seconds=self._ttl,
        )
        self._audit_decision(request, risk, "approval-required", f"request {record.id}")
        return Decision(
            allowed=False,
            risk=risk,
            reason="approval required",
            requires_approval=True,
            approval_id=record.id,
            confirmation_code=record.confirmation_code,
            tool_name=request.tool_name,
        )

    def _deny(self, request: ActionRequest, risk: RiskLevel, reason: str) -> Decision:
        self._audit_decision(request, risk, "deny", reason)
        return Decision(
            allowed=False,
            risk=risk,
            reason=reason,
            tool_name=request.tool_name,
        )

    # -- approval management ----------------------------------------------

    def approve(
        self,
        approval_id: str,
        *,
        decided_by: str = "local-user",
        confirmation: str = "",
        remember: bool = False,
    ) -> ApprovalRecord:
        from openjarvis.security.actor import current_actor

        actor = current_actor()
        if actor is not None:
            # The row and its security event name the same authenticated actor,
            # and a caller cannot substitute another device's identity.
            decided_by = actor.decided_by
        record = self._store.decide(
            approval_id,
            approve=True,
            decided_by=decided_by,
            confirmation=confirmation,
            remember=remember,
        )
        if remember:
            self._store.set_rule(
                f"intent:{record.fingerprint}",
                "allow",
                notes=f"remembered from approval {record.id}",
            )
        self._audit_text(
            "approval-granted",
            f"tool={record.tool} approval={record.id} risk={record.risk.label}"
            f" decided_by={record.decided_by}",
            "approved",
            actor=actor,
        )
        return record

    def deny(
        self,
        approval_id: str,
        *,
        decided_by: str = "local-user",
        remember: bool = False,
    ) -> ApprovalRecord:
        from openjarvis.security.actor import current_actor

        actor = current_actor()
        if actor is not None:
            decided_by = actor.decided_by
        record = self._store.decide(
            approval_id,
            approve=False,
            decided_by=decided_by,
        )
        if remember:
            self._store.set_rule(
                f"intent:{record.fingerprint}",
                "deny",
                notes=f"remembered from denial {record.id}",
            )
        self._audit_text(
            "approval-denied",
            f"tool={record.tool} approval={record.id} decided_by={record.decided_by}",
            "denied",
            actor=actor,
        )
        return record

    def pending(self) -> List[ApprovalRecord]:
        return self._store.list_pending()

    def record_outcome(
        self,
        tool_name: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        agent_id: str = "",
        success: bool,
        detail: str = "",
    ) -> None:
        """Audit what an authorized tool call actually did.

        Approval decisions are audited when they are made; without this the
        log cannot answer whether the approved action succeeded, and a failed
        consequential action would leave no trace beyond the request.
        """
        outcome = "tool-result-success" if success else "tool-result-failure"
        request = ActionRequest(
            tool_name=str(tool_name),
            params=dict(params or {}),
            agent_id=str(agent_id or ""),
        )
        preview = (
            f"gateway tool={request.tool_name} agent={request.agent_id or '-'}"
            f" result={'success' if success else 'failure'}"
        )
        if detail:
            preview = f"{preview} {detail}"
        self._audit_decision(
            request, classify_risk(request), outcome, detail or outcome
        )

    def revoke(self, scope: str, reason: str = "") -> None:
        """Revoke a ``tool:<name>`` or ``agent:<id>`` scope."""
        self._store.revoke(scope, reason)
        detail = f"scope={scope} {reason}".strip()
        self._audit_text("permission-revoked", detail, "revoked")

    def unrevoke(self, scope: str) -> None:
        self._store.unrevoke(scope)

    def close(self) -> None:
        self._store.close()

    # -- internals ---------------------------------------------------------

    @staticmethod
    def _preview(request: ActionRequest) -> str:
        text = _canonical_params(_redact_params(request.params))
        if len(text) > 400:
            text = text[:397] + "..."
        # Approval previews are persisted and audited. A password or token in
        # an argument must not become part of either record.
        try:
            from openjarvis.security.credential_stripper import CredentialStripper

            text = CredentialStripper().strip(text)
        except Exception:  # pragma: no cover - stripper always ships
            logger.debug("Could not redact the approval preview", exc_info=True)
        return text or "{}"

    def _audit_decision(
        self,
        request: ActionRequest,
        risk: RiskLevel,
        action: str,
        detail: str,
    ) -> None:
        preview = (
            f"gateway tool={request.tool_name} agent={request.agent_id or '-'}"
            f" risk={risk.label} args={self._preview(request)}"
        )
        self._audit_text(action, preview, detail)

    def _audit_text(
        self,
        action: str,
        preview: str,
        detail: str,
        *,
        actor: Any = None,
    ) -> None:
        if self._audit is None:
            return
        from openjarvis.security.actor import current_actor
        from openjarvis.security.types import SecurityEvent, SecurityEventType

        blocked = action in {"deny", "approval-required", "permission-revoked"}
        event_type = (
            SecurityEventType.TOOL_BLOCKED
            if blocked
            else SecurityEventType.TOOL_EXECUTED
        )
        # Identity comes from the authenticated context, never from the request
        # payload, and is recorded as fields so the action can be attributed
        # without putting a name into the free-text preview.
        who = actor if actor is not None else current_actor()
        identity = who.audit_fields() if who is not None else {}
        self._audit.log(
            SecurityEvent(
                event_type=event_type,
                timestamp=self._clock(),
                findings=[],
                content_preview=preview[:2048],
                action_taken=f"{action}:{detail}"[:256],
                **identity,
            )
        )
        if self._bus is not None:
            try:
                from openjarvis.core.events import EventType

                self._bus.publish(
                    EventType.SECURITY_ALERT,
                    {
                        "source": "permission_gateway",
                        "action": action,
                        "detail": detail,
                        "tool": preview[:200],
                    },
                )
            except Exception:  # pragma: no cover - event bus is best effort
                logger.debug("Could not publish gateway event", exc_info=True)


# ---------------------------------------------------------------------------
# Process-wide default gateway
# ---------------------------------------------------------------------------

_DEFAULT_GATEWAY: Optional[PermissionGateway] = None
_DEFAULT_LOCK = threading.RLock()


def get_default_gateway() -> Optional[PermissionGateway]:
    """Return the process-wide gateway, or ``None`` when not installed."""
    return _DEFAULT_GATEWAY


def install_default_gateway(
    gateway: Optional[PermissionGateway],
) -> Optional[PermissionGateway]:
    """Install *gateway* as the process-wide policy used by every executor."""
    global _DEFAULT_GATEWAY
    with _DEFAULT_LOCK:
        previous = _DEFAULT_GATEWAY
        _DEFAULT_GATEWAY = gateway
    if previous is not None and previous is not gateway:
        try:
            previous.close()
        except Exception:  # pragma: no cover - closing is best effort
            logger.debug("Could not close previous gateway", exc_info=True)
    return gateway


def reset_default_gateway() -> None:
    """Remove the process-wide gateway (used by tests and profile switches)."""
    install_default_gateway(None)


def gateway_from_config(
    config: Any,
    *,
    audit_logger: Any = None,
    bus: Any = None,
) -> PermissionGateway:
    """Build a gateway from a :class:`~openjarvis.core.config.JarvisConfig`."""
    nico = getattr(config, "nico", None)
    db_path = getattr(nico, "approvals_db_path", "") or None
    auto_max = getattr(nico, "auto_approve_max_risk", "low")
    ttl = getattr(nico, "approval_ttl_seconds", 900)
    try:
        from openjarvis.nico.rbac import rbac_from_config

        rbac = rbac_from_config(config)
    except Exception:  # pragma: no cover - policy file is optional
        logger.debug("RBAC policy unavailable", exc_info=True)
        rbac = None
    return PermissionGateway(
        db_path=db_path,
        auto_approve_max_risk=RiskLevel.parse(auto_max, default=RiskLevel.LOW),
        approval_ttl_seconds=float(ttl),
        audit_logger=audit_logger,
        bus=bus,
        rbac=rbac,
        local_subject=str(getattr(nico, "user_id", "") or ""),
    )


__all__ = [
    "ActionRequest",
    "ApprovalRecord",
    "CAPABILITY_RISK",
    "Decision",
    "GatewayStore",
    "PermissionGateway",
    "RiskLevel",
    "STATUS_APPROVED",
    "STATUS_CONSUMED",
    "STATUS_DENIED",
    "STATUS_EXPIRED",
    "STATUS_PENDING",
    "TOOL_RISK",
    "classify_risk",
    "gateway_from_config",
    "get_default_gateway",
    "install_default_gateway",
    "reset_default_gateway",
]
