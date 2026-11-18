"""Shared fixtures for the NICO test suite.

Every test runs against an isolated ``OPENJARVIS_HOME`` so no NICO state
(approvals database, audit log, config) can touch the developer's real home
directory, and the process-wide permission gateway is reset between tests.
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def isolated_openjarvis_home(tmp_path, monkeypatch):
    home = tmp_path / "openjarvis-home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("OPENJARVIS_HOME", str(home))
    monkeypatch.delenv("OPENJARVIS_IDENTITY", raising=False)
    monkeypatch.delenv("OPENJARVIS_CONFIG", raising=False)

    from openjarvis.core.config import load_config
    from openjarvis.security.memory_privacy import enable_memory_privacy
    from openjarvis.security.permission_gateway import reset_default_gateway

    reset_default_gateway()
    enable_memory_privacy(False)
    load_config.cache_clear()
    yield home
    reset_default_gateway()
    enable_memory_privacy(False)
    load_config.cache_clear()


@pytest.fixture
def gateway(tmp_path, audit_logger):
    from openjarvis.security.permission_gateway import PermissionGateway, RiskLevel

    instance = PermissionGateway(
        db_path=str(tmp_path / "approvals.db"),
        auto_approve_max_risk=RiskLevel.LOW,
        approval_ttl_seconds=60,
        audit_logger=audit_logger,
    )
    yield instance
    instance.close()


@pytest.fixture
def audit_logger(tmp_path):
    from openjarvis.security.audit import AuditLogger

    logger = AuditLogger(db_path=tmp_path / "audit-fixture.db")
    yield logger
    logger.close()
