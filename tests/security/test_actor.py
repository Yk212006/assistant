"""P0-3: the authenticated actor, its context, and identity in the audit log.

These tests use real objects — ``PermissionGateway``, ``RbacPolicy``,
``AuditLogger`` — against temporary databases, so an authorization change that
only looks right in isolation still fails here.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from typing import Any, Dict, List

import pytest

from openjarvis.nico.rbac import RbacPolicy
from openjarvis.security import audit_archives
from openjarvis.security.actor import (
    ACTOR_MOBILE,
    ACTOR_OWNER,
    ACTOR_WHATSAPP,
    Actor,
    agent_actor,
    copy_actor,
    current_actor,
    mobile_actor,
    owner_actor,
    reset_actor,
    use_actor,
    whatsapp_actor,
)
from openjarvis.security.audit import (
    AUDIT_HASH_VERSION,
    AuditLogger,
    chain_fields,
    row_chain_hash,
)
from openjarvis.security.permission_gateway import PermissionGateway
from openjarvis.security.types import SecurityEvent, SecurityEventType

OWNER = "owner-1"
READ_ONLY_TOOL = "desktop_apps"
#: Medium risk: allowed by ``trusted_device`` but above the auto-approve tier,
#: so a paired device may ask for it and still needs an approval.
MEDIUM_RISK_TOOL = "desktop_clipboard"
#: Above ``trusted_device``'s ceiling, so only the owner role can reach it.
HIGH_RISK_TOOL = "channel_send"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def clean_actor():
    """No test may inherit an actor from the one before it."""
    reset_actor()
    yield
    reset_actor()


@pytest.fixture
def policy(tmp_path) -> RbacPolicy:
    """The built-in policy with ``owner-1`` assigned the owner role."""
    return RbacPolicy.load(tmp_path / "rbac.json", default_subject=OWNER)


@pytest.fixture
def audit(tmp_path):
    logger = AuditLogger(db_path=tmp_path / "audit.db")
    yield logger
    logger.close()


@pytest.fixture
def gateway(tmp_path, policy, audit):
    def build(local_subject: str = "") -> PermissionGateway:
        return PermissionGateway(
            db_path=str(tmp_path / f"gateway-{local_subject or 'none'}.db"),
            rbac=policy,
            audit_logger=audit,
            auto_approve_max_risk="low",
            local_subject=local_subject,
        )

    return build


# ---------------------------------------------------------------------------
# The actor model
# ---------------------------------------------------------------------------


class TestActorModel:
    def test_subjects_are_namespaced_per_surface(self):
        assert owner_actor(OWNER).subject == OWNER
        assert mobile_actor({"id": "dev-a"}).subject == "mobile:dev-a"
        assert whatsapp_actor("15551234567").subject == "whatsapp:15551234567"
        assert agent_actor("researcher").subject == "researcher"

    def test_mobile_actor_requires_a_verified_device(self):
        with pytest.raises(ValueError):
            mobile_actor({})
        with pytest.raises(ValueError):
            whatsapp_actor("")

    def test_unknown_actor_type_is_refused(self):
        with pytest.raises(ValueError):
            Actor("superuser", "someone")

    def test_device_decided_by_matches_the_approval_row_convention(self):
        assert mobile_actor({"id": "dev-a"}).decided_by == "mobile-web:dev-a"
        assert whatsapp_actor("15551234567").decided_by == "whatsapp"
        assert owner_actor(OWNER).decided_by == "local-user"

    def test_audit_fields_carry_identity_and_nothing_secret(self):
        fields = mobile_actor({"id": "dev-a", "label": "phone"}).audit_fields()
        assert fields == {
            "actor_type": ACTOR_MOBILE,
            "actor_id": "dev-a",
            "device_id": "dev-a",
            "surface": "mobile-web",
        }
        assert "token" not in " ".join(fields.values()).lower()


# ---------------------------------------------------------------------------
# Context isolation
# ---------------------------------------------------------------------------


class TestContextIsolation:
    def test_no_actor_is_the_default(self):
        assert current_actor() is None

    def test_use_actor_publishes_the_actor_for_the_block(self):
        device = mobile_actor({"id": "dev-a"})
        with use_actor(device):
            assert current_actor() is device
            assert current_actor().actor_type == ACTOR_MOBILE

    def test_context_resets_after_success(self):
        with use_actor(mobile_actor({"id": "dev-a"})):
            pass
        assert current_actor() is None

    def test_context_resets_after_an_exception(self):
        with pytest.raises(RuntimeError):
            with use_actor(mobile_actor({"id": "dev-a"})):
                raise RuntimeError("boom")
        assert current_actor() is None

    def test_nested_scopes_restore_the_outer_actor(self):
        outer = owner_actor(OWNER)
        with use_actor(outer):
            with use_actor(mobile_actor({"id": "dev-a"})):
                assert current_actor().actor_type == ACTOR_MOBILE
            assert current_actor() is outer
        assert current_actor() is None

    def test_two_devices_hold_different_actors(self):
        with use_actor(mobile_actor({"id": "dev-a"})):
            first = current_actor().device_id
        with use_actor(mobile_actor({"id": "dev-b"})):
            second = current_actor().device_id
        assert (first, second) == ("dev-a", "dev-b")

    def test_concurrent_threads_do_not_share_identity(self):
        seen: Dict[int, str] = {}
        barrier = threading.Barrier(8)

        def worker(index: int) -> None:
            with use_actor(mobile_actor({"id": f"dev-{index}"})):
                barrier.wait(timeout=10)
                seen[index] = current_actor().device_id

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        assert seen == {i: f"dev-{i}" for i in range(8)}
        assert current_actor() is None

    def test_concurrent_async_tasks_do_not_share_identity(self):
        async def worker(index: int) -> str:
            with use_actor(mobile_actor({"id": f"dev-{index}"})):
                await asyncio.sleep(0.01)
                return current_actor().device_id

        async def main() -> List[str]:
            return await asyncio.gather(*(worker(i) for i in range(5)))

        assert asyncio.run(main()) == [f"dev-{i}" for i in range(5)]

    def test_background_thread_does_not_inherit_the_actor(self):
        captured: Dict[str, Any] = {}

        def background() -> None:
            captured["actor"] = current_actor()

        with use_actor(owner_actor(OWNER)):
            thread = threading.Thread(target=background)
            thread.start()
            thread.join(timeout=10)
            assert current_actor() is not None
        assert captured["actor"] is None

    def test_an_authorised_continuation_carries_the_actor_it_was_given(self):
        captured: Dict[str, Any] = {}

        with use_actor(mobile_actor({"id": "dev-a"})):
            carried = copy_actor()

        def background() -> None:
            assert current_actor() is None
            with use_actor(carried):
                captured["actor"] = current_actor()

        thread = threading.Thread(target=background)
        thread.start()
        thread.join(timeout=10)
        assert captured["actor"].device_id == "dev-a"


# ---------------------------------------------------------------------------
# PermissionGateway resolution
# ---------------------------------------------------------------------------


class TestGatewayResolution:
    def test_local_owner_still_works(self, gateway):
        decision = gateway(OWNER).authorize_tool_call(READ_ONLY_TOOL, {})
        assert decision.allowed is True

    def test_local_owner_still_needs_approval_for_a_high_risk_action(self, gateway):
        decision = gateway(OWNER).authorize_tool_call(HIGH_RISK_TOOL, {})
        assert decision.requires_approval is True
        assert "RBAC" not in decision.reason

    def test_a_mobile_device_is_never_the_local_owner(self, gateway):
        online = gateway(OWNER)
        with use_actor(mobile_actor({"id": "dev-a"})):
            decision = online.authorize_tool_call(HIGH_RISK_TOOL, {})
        assert decision.allowed is False
        assert decision.requires_approval is False
        assert "trusted_device" in decision.reason
        assert "exceeds the medium ceiling" in decision.reason

    def test_missing_identity_does_not_become_the_owner(self, gateway):
        decision = gateway("").authorize_tool_call(READ_ONLY_TOOL, {})
        assert decision.allowed is False
        assert "no authenticated subject" in decision.reason

    def test_an_agent_keeps_its_own_assignment(self, tmp_path, policy, audit):
        policy.assignments["researcher"] = "read_only"
        online = PermissionGateway(
            db_path=str(tmp_path / "gateway-agent.db"),
            rbac=policy,
            audit_logger=audit,
            auto_approve_max_risk="low",
            local_subject=OWNER,
        )
        decision = online.authorize_tool_call(HIGH_RISK_TOOL, {}, agent_id="researcher")
        assert decision.allowed is False
        assert "read_only" in decision.reason

    def test_an_explicit_assignment_overrides_the_surface_role(
        self, tmp_path, policy, audit
    ):
        policy.assignments["mobile:dev-a"] = "owner"
        online = PermissionGateway(
            db_path=str(tmp_path / "gateway-assigned.db"),
            rbac=policy,
            audit_logger=audit,
            auto_approve_max_risk="low",
            local_subject="",
        )
        with use_actor(mobile_actor({"id": "dev-a"})):
            decision = online.authorize_tool_call(HIGH_RISK_TOOL, {})
        # Owner role now applies, so this is an approval question, not a denial.
        assert decision.requires_approval is True
        assert "RBAC" not in decision.reason

    def test_device_identity_is_not_taken_from_the_request(self, gateway, audit):
        online = gateway("")
        with use_actor(mobile_actor({"id": "dev-a"})):
            online.authorize_tool_call(
                HIGH_RISK_TOOL,
                {"device_id": "dev-b", "actor_id": "dev-b", "surface": "owner"},
            )
        events = audit.query(event_type=SecurityEventType.TOOL_BLOCKED.value)
        assert events, "the denial must be audited"
        # Identity was derived from the authenticated actor, not the payload.
        assert events[0].actor_id == "dev-a"
        assert events[0].device_id == "dev-a"
        assert events[0].surface == "mobile-web"
        assert "trusted_device" in events[0].action_taken

    def test_a_device_cannot_grant_itself_owner_by_dropping_the_actor(self, gateway):
        online = gateway(OWNER)
        with use_actor(mobile_actor({"id": "dev-a"})):
            denied = online.authorize_tool_call(HIGH_RISK_TOOL, {})
        allowed = online.authorize_tool_call(HIGH_RISK_TOOL, {})
        assert denied.allowed is False
        assert allowed.requires_approval is True


# ---------------------------------------------------------------------------
# Approvals and audit attribution
# ---------------------------------------------------------------------------


class TestApprovalAttribution:
    def test_approval_records_the_authenticated_device(self, gateway):
        online = gateway("")
        with use_actor(mobile_actor({"id": "dev-a"})):
            decision = online.authorize_tool_call(MEDIUM_RISK_TOOL, {"text": "hi"})
            record = online.approve(decision.approval_id, decided_by="mobile")
        assert decision.requires_approval is True
        assert record.decided_by == "mobile-web:dev-a"

    def test_approval_row_and_its_security_event_agree(self, gateway, audit):
        online = gateway("")
        device = mobile_actor({"id": "dev-a"})
        with use_actor(device):
            decision = online.authorize_tool_call(MEDIUM_RISK_TOOL, {"text": "hi"})
            record = online.approve(decision.approval_id, decided_by="mobile")
        events = audit.query(event_type=SecurityEventType.TOOL_EXECUTED.value)
        granted = [
            event
            for event in events
            if event.action_taken.startswith("approval-granted")
        ]
        assert granted
        assert granted[0].actor_id == device.actor_id
        assert granted[0].device_id == device.device_id
        # The row and the event name the same actor.
        assert record.decided_by == f"mobile-web:{device.device_id}"
        assert record.decided_by in granted[0].content_preview

    def test_a_denial_is_attributed_too(self, gateway, audit):
        online = gateway("")
        with use_actor(whatsapp_actor("15551234567")):
            decision = online.authorize_tool_call(MEDIUM_RISK_TOOL, {"text": "hi"})
            record = online.deny(decision.approval_id, decided_by="whatsapp")
        assert record.decided_by == "whatsapp"
        # Approval decisions keep their existing event classification; only the
        # identity fields are new.
        denied = [
            event
            for event in audit.query(event_type=SecurityEventType.TOOL_EXECUTED.value)
            if event.action_taken.startswith("approval-denied")
        ]
        assert denied
        assert denied[0].actor_type == ACTOR_WHATSAPP
        assert denied[0].actor_id == "15551234567"


# ---------------------------------------------------------------------------
# SecurityEvent identity and chain compatibility
# ---------------------------------------------------------------------------


def _legacy_log(path, rows) -> None:
    """Write rows exactly as the pre-P0-3 code did: eight columns, version 1."""
    connection = sqlite3.connect(path)
    connection.execute(
        """
        CREATE TABLE security_events (
            id INTEGER PRIMARY KEY,
            timestamp REAL,
            event_type TEXT,
            findings_json TEXT,
            content_preview TEXT,
            action_taken TEXT,
            row_hash TEXT DEFAULT '',
            prev_hash TEXT DEFAULT ''
        )
        """
    )
    previous = ""
    for rid, stamp, preview, action in rows:
        digest = row_chain_hash(previous, stamp, "tool_executed", "[]", preview, action)
        connection.execute(
            "INSERT INTO security_events (id, timestamp, event_type,"
            " findings_json, content_preview, action_taken, row_hash, prev_hash)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (rid, stamp, "tool_executed", "[]", preview, action, digest, previous),
        )
        previous = digest
    connection.commit()
    connection.close()


class TestAuditIdentity:
    def test_a_new_event_carries_the_authenticated_actor(self, gateway, audit):
        online = gateway("")
        with use_actor(mobile_actor({"id": "dev-a", "label": "phone"})):
            online.authorize_tool_call(READ_ONLY_TOOL, {})
        events = audit.query(event_type=SecurityEventType.TOOL_EXECUTED.value)
        assert events
        assert events[0].actor_type == ACTOR_MOBILE
        assert events[0].actor_id == "dev-a"
        assert events[0].device_id == "dev-a"
        assert events[0].surface == "mobile-web"

    def test_a_local_owner_event_records_the_owner(self, gateway, audit):
        online = gateway(OWNER)
        with use_actor(owner_actor(OWNER)):
            online.authorize_tool_call(READ_ONLY_TOOL, {})
        events = audit.query(event_type=SecurityEventType.TOOL_EXECUTED.value)
        assert events[0].actor_type == ACTOR_OWNER
        assert events[0].actor_id == OWNER

    def test_actor_identity_is_covered_by_the_chain_hash(
        self, gateway, audit, tmp_path
    ):
        online = gateway("")
        with use_actor(mobile_actor({"id": "dev-a"})):
            online.authorize_tool_call(READ_ONLY_TOOL, {})
        assert audit.verify_chain() == (True, None)

        connection = sqlite3.connect(tmp_path / "audit.db")
        row_id = connection.execute(
            "SELECT id FROM security_events ORDER BY id DESC LIMIT 1"
        ).fetchone()[0]
        connection.execute(
            "UPDATE security_events SET actor_id = 'dev-b' WHERE id = ?", (row_id,)
        )
        connection.commit()
        after = AuditLogger(db_path=tmp_path / "audit.db")
        try:
            assert after.verify_chain() == (False, row_id)
        finally:
            after.close()

    def test_legacy_rows_stay_readable_and_verifiable(self, tmp_path):
        path = tmp_path / "legacy.db"
        _legacy_log(
            path,
            [
                (1, 1.0, "first", "allow"),
                (2, 2.0, "second", "deny"),
            ],
        )
        logger = AuditLogger(db_path=path)
        try:
            assert logger.verify_chain() == (True, None)
            events = logger.query()
            assert [event.content_preview for event in events] == ["second", "first"]
            # No actor was recorded then, and none is invented now.
            assert all(event.actor_type == "" for event in events)
            assert all(event.device_id == "" for event in events)

            logger.log(
                SecurityEvent(
                    event_type=SecurityEventType.TOOL_EXECUTED,
                    timestamp=3.0,
                    findings=[],
                    content_preview="third",
                    action_taken="allow",
                    actor_type=ACTOR_MOBILE,
                    actor_id="dev-a",
                    device_id="dev-a",
                    surface="mobile-web",
                )
            )
            # Mixed grammars in one chain still verify: each row uses its own.
            assert logger.verify_chain() == (True, None)
        finally:
            logger.close()

    def test_migration_is_idempotent(self, tmp_path):
        path = tmp_path / "audit.db"
        first = AuditLogger(db_path=path)
        first.log(
            SecurityEvent(
                event_type=SecurityEventType.TOOL_EXECUTED,
                timestamp=1.0,
                findings=[],
                content_preview="one",
                action_taken="allow",
                actor_type=ACTOR_MOBILE,
                actor_id="dev-a",
                device_id="dev-a",
            )
        )
        first.close()
        second = AuditLogger(db_path=path)
        try:
            columns = [
                row[1]
                for row in second._conn.execute("PRAGMA table_info(security_events)")
            ]
            assert columns.count("actor_type") == 1
            assert columns.count("hash_version") == 1
            assert second.verify_chain() == (True, None)
        finally:
            second.close()

    def test_an_archive_without_actor_columns_still_verifies(self, tmp_path):
        archive = tmp_path / "legacy.archive-2-deadbeef0000.db"
        _legacy_log(archive, [(1, 1.0, "old", "allow")])
        records = audit_archives.read_records(archive)
        assert records[0]["content_preview"] == "old"
        rows, error = audit_archives._read_rows(archive)
        assert error is None
        assert chain_fields(rows[0]) == ("", "", "", "", 1)
        assert audit_archives._verify_rows(rows, "")[0] == audit_archives.VALID

    def test_a_new_archive_keeps_actor_identity_and_verifies(self, tmp_path):
        path = tmp_path / "audit.db"
        logger = AuditLogger(db_path=path)
        try:
            for index in range(3):
                logger.log(
                    SecurityEvent(
                        event_type=SecurityEventType.TOOL_EXECUTED,
                        timestamp=1000.0 + index,
                        findings=[],
                        content_preview=f"turn-{index}",
                        action_taken="allow",
                        actor_type=ACTOR_MOBILE,
                        actor_id="dev-a",
                        device_id="dev-a",
                        surface="mobile-web",
                    )
                )
            plan = logger.prune(1, now=10_000_000.0)
            assert plan["deleted"] == 3
        finally:
            logger.close()

        report = audit_archives.inspect(path, probe_leases=False)
        assert report.ok is True
        archived = audit_archives.read_records(report.archives[0].path)
        assert archived[0]["actor_type"] == ACTOR_MOBILE
        assert archived[0]["device_id"] == "dev-a"

    def test_the_hash_version_is_recorded_for_new_rows(self, audit):
        audit.log(
            SecurityEvent(
                event_type=SecurityEventType.TOOL_EXECUTED,
                timestamp=1.0,
                findings=[],
                action_taken="allow",
            )
        )
        version = audit._conn.execute(
            "SELECT hash_version FROM security_events ORDER BY id DESC LIMIT 1"
        ).fetchone()[0]
        assert int(version) == AUDIT_HASH_VERSION
