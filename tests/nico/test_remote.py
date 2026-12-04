"""Tests for remote bind policy, Tailscale discovery and device tokens."""

from __future__ import annotations

import http.client
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any, Dict

import pytest

from openjarvis.nico import tls
from openjarvis.nico.remote import (
    DeviceRegistry,
    NicoRemoteError,
    TailnetBindWatcher,
    evaluate_bind,
    find_tailscale_ipv4,
    is_tailscale_address,
    probe_https_api,
    remote_diagnostics,
    remote_status,
    tailscale_report,
)

TAILSCALE_JSON = {
    "BackendState": "Running",
    "Self": {
        "HostName": "yatin-desktop",
        "DNSName": "yatin-desktop.tailnet-abc.ts.net.",
        "TailscaleIPs": ["100.101.102.103", "fd7a:115c:a1e0::1"],
    },
}

TAILNET_REPORT = {
    "installed": True,
    "state": "Running",
    "hostname": "yatin-desktop",
    "dns_name": "yatin-desktop.tailnet-abc.ts.net",
    "ips": ["100.101.102.103"],
    "error": "",
}


def runner_returning(payload: Dict[str, Any]):
    def run(argv):
        assert list(argv)[1:3] == ["status", "--json"]
        return json.dumps(payload)

    return run


class TestTailscaleReport:
    def test_reports_running_tailnet(self):
        report = tailscale_report(
            executable="tailscale", runner=runner_returning(TAILSCALE_JSON)
        )
        assert report["installed"] is True
        assert report["state"] == "Running"
        assert report["hostname"] == "yatin-desktop"
        assert "100.101.102.103" in report["ips"]
        assert report["error"] == ""

    def test_missing_cli_is_reported_not_guessed(self):
        report = tailscale_report(executable="")
        assert report["installed"] is False
        assert report["state"] == "not-installed"
        assert "not installed" in report["error"].lower()

    def test_stopped_backend_keeps_an_error(self):
        report = tailscale_report(
            executable="tailscale",
            runner=runner_returning({"BackendState": "Stopped", "Self": {}}),
        )
        assert report["state"] == "Stopped"
        assert "not reachable" in report["error"]

    def test_unreadable_json_is_an_error(self):
        report = tailscale_report(executable="tailscale", runner=lambda argv: "{oops")
        assert report["state"] == "error"
        assert "unreadable" in report["error"].lower()

    def test_failed_command_is_an_error(self):
        def boom(argv):
            raise NicoRemoteError("tailscale status exited 1: not logged in")

        report = tailscale_report(executable="tailscale", runner=boom)
        assert report["state"] == "error"
        assert "not logged in" in report["error"]


class TestTailscaleAddresses:
    @pytest.mark.parametrize(
        "value,expected",
        [
            ("100.64.0.1", True),
            ("100.127.255.254", True),
            ("100.63.255.255", False),
            ("100.128.0.0", False),
            ("192.168.1.10", False),
            ("fd7a:115c:a1e0::1", False),
            ("not-an-ip", False),
            ("", False),
        ],
    )
    def test_range(self, value, expected):
        assert is_tailscale_address(value) is expected

    def test_find_prefers_ipv4(self):
        report = {
            "installed": True,
            "state": "Running",
            "ips": ["fd7a:115c:a1e0::1", "100.101.102.103"],
        }
        assert find_tailscale_ipv4(report) == "100.101.102.103"

    def test_find_falls_back_to_local_addresses(self, monkeypatch):
        monkeypatch.setattr(
            "openjarvis.nico.remote.local_addresses",
            lambda: ["192.168.1.5", "100.90.9.9"],
        )
        report = {"installed": True, "state": "Running", "ips": []}
        assert find_tailscale_ipv4(report) == "100.90.9.9"

    def test_find_returns_empty_without_tailscale(self, monkeypatch):
        monkeypatch.setattr(
            "openjarvis.nico.remote.local_addresses", lambda: ["192.168.1.5"]
        )
        report = {"installed": False, "state": "not-installed", "ips": []}
        assert find_tailscale_ipv4(report) == ""


class TestBindPolicy:
    @pytest.mark.parametrize("host", ["", "localhost", "127.0.0.1", "::1"])
    def test_loopback_always_allowed(self, host):
        decision = evaluate_bind(host)
        assert decision.allowed is True
        assert decision.kind == "loopback"

    def test_wildcard_is_refused_by_default(self):
        decision = evaluate_bind("0.0.0.0")
        assert decision.allowed is False
        assert decision.kind == "wildcard"
        assert "every interface" in decision.reason

    def test_wildcard_needs_explicit_network_opt_in(self):
        decision = evaluate_bind("0.0.0.0", allow_network=True)
        assert decision.allowed is True
        assert "any network" in decision.warning

    def test_lan_is_refused_without_opt_in(self):
        decision = evaluate_bind("192.168.1.10")
        assert decision.allowed is False
        assert decision.kind == "lan"
        assert "--tailscale" in decision.reason

    def test_lan_can_be_allowed_explicitly(self):
        decision = evaluate_bind("192.168.1.10", allow_network=True)
        assert decision.allowed is True
        assert decision.warning

    def test_tailnet_address_is_allowed(self):
        decision = evaluate_bind("100.101.102.103")
        assert decision.allowed is True
        assert decision.kind == "tailscale"

    def test_tailscale_only_refuses_lan(self):
        decision = evaluate_bind("192.168.1.10", tailscale_only=True)
        assert decision.allowed is False
        assert "Tailscale-only" in decision.reason

    def test_tailscale_only_refuses_unreported_tailnet_address(self):
        report = {"installed": True, "state": "Running", "ips": ["100.1.1.1"]}
        decision = evaluate_bind("100.101.102.103", tailscale_only=True, report=report)
        assert decision.allowed is False
        assert "does not report" in decision.reason

    def test_tailscale_only_accepts_reported_address(self):
        report = {"installed": True, "state": "Running", "ips": ["100.101.102.103"]}
        decision = evaluate_bind("100.101.102.103", tailscale_only=True, report=report)
        assert decision.allowed is True

    def test_hostname_is_refused(self):
        decision = evaluate_bind("nico.example.com")
        assert decision.allowed is False
        assert decision.kind == "invalid"


class TestDeviceRegistry:
    def test_issue_and_verify(self, tmp_path):
        registry = DeviceRegistry(tmp_path / "devices.db", clock=lambda: 1000.0)
        issued = registry.issue("Pixel 9")
        assert issued["token"].startswith("nico_")
        assert len(issued["id"]) == 16
        device = registry.verify(issued["token"])
        assert device is not None
        assert device["id"] == issued["id"]
        assert device["label"] == "Pixel 9"
        assert device["last_seen"]
        registry.close()

    def test_tokens_are_unique(self, tmp_path):
        registry = DeviceRegistry(tmp_path / "devices.db")
        tokens = {registry.issue(f"d{index}")["token"] for index in range(20)}
        assert len(tokens) == 20
        registry.close()

    def test_only_the_digest_is_stored(self, tmp_path):
        registry = DeviceRegistry(tmp_path / "devices.db")
        issued = registry.issue("laptop")
        registry.close()
        text = (tmp_path / "devices.db").read_bytes()
        assert issued["token"].encode() not in text
        assert b"token_hash" in text

    def test_unknown_and_malformed_tokens(self, tmp_path):
        registry = DeviceRegistry(tmp_path / "devices.db")
        registry.issue("phone")
        assert registry.verify("nico_" + "a" * 32) is None
        assert registry.verify("not-a-token") is None
        assert registry.verify("") is None
        registry.close()

    def test_revoke_one_device_keeps_the_other(self, tmp_path):
        registry = DeviceRegistry(tmp_path / "devices.db")
        phone = registry.issue("phone")
        laptop = registry.issue("laptop")
        assert registry.revoke(phone["id"]) is True
        assert registry.verify(phone["token"]) is None
        assert registry.verify(laptop["token"]) is not None
        assert registry.count() == 1
        assert registry.revoke(phone["id"]) is False
        registry.close()

    def test_revoke_requires_an_id(self, tmp_path):
        registry = DeviceRegistry(tmp_path / "devices.db")
        with pytest.raises(NicoRemoteError):
            registry.revoke("")
        registry.close()

    def test_list_hides_tokens_and_flags_revoked(self, tmp_path):
        registry = DeviceRegistry(tmp_path / "devices.db")
        issued = registry.issue("tablet")
        registry.revoke(issued["id"])
        listed = registry.list()
        assert listed[0]["revoked"] is True
        assert "token" not in listed[0]
        assert issued["token"] not in json.dumps(listed)
        registry.close()

    def test_registry_survives_a_new_instance(self, tmp_path):
        first = DeviceRegistry(tmp_path / "devices.db")
        issued = first.issue("phone")
        first.close()
        second = DeviceRegistry(tmp_path / "devices.db")
        assert second.verify(issued["token"]) is not None
        second.close()

    @pytest.mark.parametrize(
        "label", ["", "x" * 65, "bad\nlabel", "emoji \U0001f600 device"]
    )
    def test_label_validation(self, tmp_path, label):
        registry = DeviceRegistry(tmp_path / "devices.db")
        if label == "":
            assert registry.issue(label)["label"] == "device"
        else:
            with pytest.raises(NicoRemoteError):
                registry.issue(label)
        registry.close()

    @pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
    def test_registry_file_is_private(self, tmp_path):
        registry = DeviceRegistry(tmp_path / "devices.db")
        registry.issue("phone")
        registry.close()
        assert (tmp_path / "devices.db").stat().st_mode & 0o777 == 0o600


class TestRemoteStatus:
    def test_reports_devices_pairing_and_tailscale(self, tmp_path):
        from openjarvis.nico.mobile import PairingStore

        config = SimpleNamespace(
            nico=SimpleNamespace(
                remote_tailscale_only=True,
                device_registry_file=str(tmp_path / "devices.db"),
                mobile_pairing_file=str(tmp_path / "pairing.json"),
            )
        )
        PairingStore(tmp_path / "pairing.json").pair()
        registry = DeviceRegistry(tmp_path / "devices.db")
        registry.issue("phone")
        report = {
            "installed": True,
            "state": "Running",
            "hostname": "desk",
            "ips": ["100.101.2.3"],
            "error": "",
        }
        payload = remote_status(config, registry=registry, report=report)
        assert payload["tailscale_bind"] == "100.101.2.3"
        assert payload["tailscale_only"] is True
        assert payload["active_devices"] == 1
        assert payload["pairing"]["paired"] is True
        registry.close()


class TestDeviceTokenOnTheWebApi:
    @pytest.fixture
    def server(self, tmp_path):
        from openjarvis.nico.mobile import NicoMobileChat, PairingStore
        from openjarvis.nico.mobile_web import create_mobile_server

        pairing = PairingStore(tmp_path / "pairing.json")
        code = pairing.pair()
        registry = DeviceRegistry(tmp_path / "devices.db")
        config = SimpleNamespace(
            nico=SimpleNamespace(
                assistant_name="NICO",
                mobile_max_history=5,
                mobile_allow_approvals=True,
                auto_approve_max_risk="low",
                whatsapp_enabled=False,
                whatsapp_allowlist="",
                whatsapp_accounts=[],
                mobile_db_path=str(tmp_path / "mobile.db"),
            ),
            channel=SimpleNamespace(whatsapp_baileys=None),
        )
        chat = NicoMobileChat(config, ask=lambda prompt, prior: f"echo: {prompt}")
        instance = create_mobile_server(
            chat, pairing, host="127.0.0.1", port=0, devices=registry
        )
        thread = threading.Thread(target=instance.serve_forever, daemon=True)
        thread.start()
        yield SimpleNamespace(
            server=instance, registry=registry, pairing=pairing, code=code
        )
        instance.shutdown()
        instance.server_close()
        thread.join(timeout=5)
        registry.close()
        chat.close()

    @staticmethod
    def get(server, path, token=None):
        host, port = server.server_address[:2]
        connection = http.client.HTTPConnection(str(host), int(port), timeout=5)
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        try:
            connection.request("GET", path, headers=headers)
            response = connection.getresponse()
            body = response.read().decode("utf-8")
            return response.status, json.loads(body)
        finally:
            connection.close()

    def test_device_token_authenticates(self, server):
        issued = server.registry.issue("phone")
        status, payload = self.get(server.server, "/v1/mobile/status", issued["token"])
        assert status == 200
        assert payload["device_label"] == "phone"
        assert payload["devices"] == 1

    def test_revoked_device_token_is_refused(self, server):
        issued = server.registry.issue("phone")
        server.registry.revoke(issued["id"])
        status, payload = self.get(server.server, "/v1/mobile/status", issued["token"])
        assert status == 401
        assert payload["code"] == "bad-device"

    def test_pairing_code_is_not_an_api_credential(self, server):
        status, payload = self.get(server.server, "/v1/mobile/status", server.code)
        assert status == 401
        assert payload["code"] == "bad-device"

    def test_missing_token_is_unpaired(self, server):
        status, payload = self.get(server.server, "/v1/mobile/status", None)
        assert status == 401
        assert payload["code"] == "unpaired"


class TestDeviceEnrollment:
    """P0-1: ``POST /v1/mobile/pair`` trades the pairing code for a token."""

    @pytest.fixture
    def server(self, tmp_path):
        from openjarvis.nico.mobile import NicoMobileChat, PairingStore
        from openjarvis.nico.mobile_web import create_mobile_server

        pairing = PairingStore(tmp_path / "pairing.json")
        code = pairing.pair()
        registry = DeviceRegistry(tmp_path / "devices.db")
        config = SimpleNamespace(
            nico=SimpleNamespace(
                assistant_name="NICO",
                mobile_max_history=5,
                mobile_allow_approvals=True,
                auto_approve_max_risk="low",
                whatsapp_enabled=False,
                whatsapp_allowlist="",
                whatsapp_accounts=[],
                mobile_db_path=str(tmp_path / "mobile.db"),
            ),
            channel=SimpleNamespace(whatsapp_baileys=None),
        )
        chat = NicoMobileChat(config, ask=lambda prompt, prior: f"echo: {prompt}")
        instance = create_mobile_server(
            chat, pairing, host="127.0.0.1", port=0, devices=registry
        )
        thread = threading.Thread(target=instance.serve_forever, daemon=True)
        thread.start()
        yield SimpleNamespace(
            server=instance,
            registry=registry,
            pairing=pairing,
            chat=chat,
            code=code,
            db=tmp_path / "devices.db",
            tmp_path=tmp_path,
        )
        instance.shutdown()
        instance.server_close()
        thread.join(timeout=5)
        registry.close()
        chat.close()

    @staticmethod
    def call(server, method, path, *, body=None, token=None, headers=None):
        host, port = server.server_address[:2]
        connection = http.client.HTTPConnection(str(host), int(port), timeout=5)
        request_headers = dict(headers or {})
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            request_headers.setdefault("Content-Type", "application/json")
        if token:
            request_headers["Authorization"] = f"Bearer {token}"
        try:
            connection.request(method, path, body=payload, headers=request_headers)
            response = connection.getresponse()
            text = response.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(text)
            except ValueError:
                parsed = {}
            return response.status, parsed, text
        finally:
            connection.close()

    def enroll(self, server, label="", *, code=None):
        return self.call(
            server.server,
            "POST",
            "/v1/mobile/pair",
            body={"code": server.code if code is None else code, "label": label},
        )

    # -- issuance ----------------------------------------------------------

    def test_pairing_issues_a_device_token(self, server):
        status, payload, _ = self.enroll(server, "phone")
        assert status == 200
        assert payload["status"] == "paired"
        assert payload["token"].startswith("nico_")
        assert payload["device_id"]
        assert payload["label"] == "phone"
        assert server.registry.verify(payload["token"])["id"] == payload["device_id"]

    def test_the_token_is_not_the_pairing_code(self, server):
        status, payload, text = self.enroll(server, "phone")
        assert status == 200
        assert payload["token"] != server.code
        assert server.code not in text
        assert "code" not in payload

    def test_two_devices_get_different_tokens(self, server):
        phone = self.enroll(server, "phone")[1]
        tablet = self.enroll(server, "tablet")[1]
        assert phone["token"] != tablet["token"]
        assert phone["device_id"] != tablet["device_id"]

    def test_both_devices_are_registered_independently(self, server):
        phone = self.enroll(server, "phone")[1]
        tablet = self.enroll(server, "tablet")[1]
        listed = {row["id"]: row for row in server.registry.list()}
        assert set(listed) == {phone["device_id"], tablet["device_id"]}
        assert listed[phone["device_id"]]["label"] == "phone"
        assert listed[tablet["device_id"]]["label"] == "tablet"
        assert server.registry.count() == 2

    # -- authentication ----------------------------------------------------

    def test_each_token_authenticates_only_its_own_device(self, server):
        phone = self.enroll(server, "phone")[1]
        tablet = self.enroll(server, "tablet")[1]
        _, phone_status, _ = self.call(
            server.server, "GET", "/v1/mobile/status", token=phone["token"]
        )
        _, tablet_status, _ = self.call(
            server.server, "GET", "/v1/mobile/status", token=tablet["token"]
        )
        assert phone_status["device_id"] == phone["device_id"]
        assert phone_status["device_label"] == "phone"
        assert tablet_status["device_id"] == tablet["device_id"]
        assert tablet_status["device_label"] == "tablet"

    def test_a_device_cannot_claim_another_identity(self, server):
        phone = self.enroll(server, "phone")[1]
        tablet = self.enroll(server, "tablet")[1]
        status, payload, _ = self.call(
            server.server,
            "GET",
            "/v1/mobile/status",
            token=phone["token"],
            headers={
                "X-NICO-Device": tablet["device_id"],
                "X-NICO-Device-Id": tablet["device_id"],
            },
        )
        assert status == 200
        assert payload["device_id"] == phone["device_id"]
        assert payload["device_id"] != tablet["device_id"]

    def test_device_token_authenticates_chat(self, server):
        phone = self.enroll(server, "phone")[1]
        status, payload, _ = self.call(
            server.server,
            "POST",
            "/v1/mobile/chat",
            body={"message": "hello"},
            token=phone["token"],
        )
        assert status == 200
        assert payload["reply"] == "echo: hello"

    def test_unauthenticated_request_is_denied(self, server):
        status, payload, _ = self.call(server.server, "GET", "/v1/mobile/status")
        assert status == 401
        assert payload["code"] == "unpaired"

    def test_owner_api_key_is_not_a_mobile_credential(self, server):
        status, payload, _ = self.call(
            server.server, "GET", "/v1/mobile/status", token="owner-master-api-key"
        )
        assert status == 401
        assert payload["code"] == "bad-device"

    # -- revocation --------------------------------------------------------

    def test_revoking_one_device_leaves_the_other_working(self, server):
        phone = self.enroll(server, "phone")[1]
        tablet = self.enroll(server, "tablet")[1]
        assert server.registry.revoke(phone["device_id"]) is True

        status, payload, _ = self.call(
            server.server, "GET", "/v1/mobile/status", token=phone["token"]
        )
        assert status == 401
        assert payload["code"] == "bad-device"

        status, payload, _ = self.call(
            server.server, "GET", "/v1/mobile/status", token=tablet["token"]
        )
        assert status == 200
        assert payload["device_id"] == tablet["device_id"]
        assert server.registry.count() == 1

    def test_revoked_device_must_enroll_again(self, server):
        phone = self.enroll(server, "phone")[1]
        server.registry.revoke(phone["device_id"])

        status, payload, _ = self.call(
            server.server, "GET", "/v1/mobile/status", token=phone["token"]
        )
        assert status == 401
        assert payload["code"] == "bad-device"

        again = self.enroll(server, "phone")[1]
        assert again["device_id"] != phone["device_id"]
        assert again["token"] != phone["token"]
        status, payload, _ = self.call(
            server.server, "GET", "/v1/mobile/status", token=again["token"]
        )
        assert status == 200
        assert payload["device_id"] == again["device_id"]

    def test_token_survives_a_backend_restart(self, server):
        from openjarvis.nico.mobile_web import create_mobile_server

        enrolled = self.enroll(server, "phone")[1]
        restarted_registry = DeviceRegistry(server.db)
        restarted = create_mobile_server(
            server.chat,
            server.pairing,
            host="127.0.0.1",
            port=0,
            devices=restarted_registry,
        )
        thread = threading.Thread(target=restarted.serve_forever, daemon=True)
        thread.start()
        try:
            status, payload, _ = self.call(
                restarted, "GET", "/v1/mobile/status", token=enrolled["token"]
            )
        finally:
            restarted.shutdown()
            restarted.server_close()
            thread.join(timeout=5)
            restarted_registry.close()
        assert status == 200
        assert payload["device_id"] == enrolled["device_id"]

    # -- leakage -----------------------------------------------------------

    def test_device_list_never_shows_tokens(self, server):
        phone = self.enroll(server, "phone")[1]
        tablet = self.enroll(server, "tablet")[1]
        listed = server.registry.list()
        blob = json.dumps(listed)
        for issued in (phone, tablet):
            assert issued["token"] not in blob
        assert "token" not in listed[0]

        _, _, text = self.call(
            server.server, "GET", "/v1/mobile/status", token=phone["token"]
        )
        assert phone["token"] not in text

    def test_storage_holds_only_token_digests(self, server):
        import hashlib
        import sqlite3

        issued = self.enroll(server, "phone")[1]
        needle = issued["token"].encode()
        for path in server.tmp_path.rglob("*"):
            if path.is_file():
                assert needle not in path.read_bytes(), path
        with sqlite3.connect(str(server.db)) as connection:
            stored = [
                row[0] for row in connection.execute("SELECT token_hash FROM devices")
            ]
        assert stored == [hashlib.sha256(issued["token"].encode()).hexdigest()]
        assert issued["token"] not in stored

    def test_failed_pairing_does_not_leak_secrets(self, server):
        status, payload, text = self.enroll(server, code="AAAA-AAAA-AAAA")
        assert status == 401
        assert payload["code"] == "bad-code"
        assert "token" not in payload
        assert server.code not in text
        assert server.registry.count() == 0

    def test_unknown_token_response_does_not_echo_it(self, server):
        candidate = "nico_" + "A" * 32
        status, payload, text = self.call(
            server.server, "GET", "/v1/mobile/status", token=candidate
        )
        assert status == 401
        assert payload["code"] == "bad-device"
        assert candidate not in text

    # -- enrollment boundary -----------------------------------------------

    def test_invalid_pairing_code_issues_nothing(self, server):
        status, payload, _ = self.enroll(server, "phone", code="AAAA-AAAA-AAAA")
        assert status == 401
        assert "token" not in payload
        assert server.registry.count(active_only=False) == 0

    def test_cross_origin_enrollment_is_refused(self, server):
        status, payload, _ = self.call(
            server.server,
            "POST",
            "/v1/mobile/pair",
            body={"code": server.code, "label": "evil"},
            headers={"Origin": "http://evil.example"},
        )
        assert status == 403
        assert payload["code"] == "origin"
        assert server.registry.count(active_only=False) == 0

    def test_label_defaults_from_the_user_agent(self, server):
        status, payload, _ = self.call(
            server.server,
            "POST",
            "/v1/mobile/pair",
            body={"code": server.code},
            headers={
                "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X)"
            },
        )
        assert status == 200
        assert payload["label"] == "iPhone"

    def test_an_invalid_label_is_refused_without_enrolling(self, server):
        status, payload, _ = self.enroll(server, "bad/../label")
        assert status == 400
        assert payload["code"] == "invalid-label"
        assert server.registry.count(active_only=False) == 0

    # -- client and CLI ----------------------------------------------------

    def test_client_stores_a_token_not_the_pairing_code(self, server):
        status, _, js = self.call(server.server, "GET", "/m/app.js")
        assert status == 200
        assert "nico.device-token" in js
        assert "setToken(data.code)" not in js
        assert "get('pair')" not in js

    def test_cli_device_commands_remain_compatible(self, monkeypatch, tmp_path):
        from click.testing import CliRunner

        from openjarvis.cli.remote_cmd import remote

        config = SimpleNamespace(
            nico=SimpleNamespace(device_registry_file=str(tmp_path / "devices.db"))
        )
        monkeypatch.setattr("openjarvis.core.config.load_config", lambda: config)
        runner = CliRunner()

        issued = runner.invoke(remote, ["devices", "issue", "tablet", "--json"])
        assert issued.exit_code == 0, issued.output
        payload = json.loads(issued.output)
        assert payload["token"].startswith("nico_")

        listed = runner.invoke(remote, ["devices", "list", "--json"])
        assert listed.exit_code == 0, listed.output
        assert payload["token"] not in listed.output
        assert payload["id"] in listed.output

        revoked = runner.invoke(remote, ["devices", "revoke", payload["id"]])
        assert revoked.exit_code == 0, revoked.output
        assert "Revoked" in revoked.output


# ---------------------------------------------------------------------------
# P0-2: credential lifetime and renewal
# ---------------------------------------------------------------------------


class _Clock:
    """Deterministic clock so expiry tests never sleep or read the wall clock."""

    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


def _iso(moment: float) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(moment, tz=timezone.utc).isoformat()


class TestDeviceTokenLifetime:
    """C1: device tokens expire, and expired is not the same as revoked."""

    TTL = 3600.0

    @pytest.fixture
    def clock(self):
        return _Clock()

    @pytest.fixture
    def registry(self, tmp_path, clock):
        instance = DeviceRegistry(
            tmp_path / "devices.db", clock=clock, ttl_seconds=self.TTL
        )
        yield instance
        instance.close()

    def test_issued_token_records_a_deadline(self, registry, clock):
        issued = registry.issue("phone")
        assert issued["expires_at"] == _iso(clock.now + self.TTL)
        assert issued["created_at"] == _iso(clock.now)
        assert "token_hash" not in issued

    def test_valid_token_works_before_expiry(self, registry, clock):
        issued = registry.issue("phone")
        clock.advance(self.TTL - 1)
        assert registry.verify(issued["token"])["id"] == issued["id"]

    def test_exactly_at_expiry_is_rejected(self, registry, clock):
        issued = registry.issue("phone")
        clock.advance(self.TTL)
        assert registry.verify(issued["token"]) is None
        assert registry.inspect(issued["token"])[0] == "expired"

    def test_just_after_expiry_is_rejected(self, registry, clock):
        issued = registry.issue("phone")
        clock.advance(self.TTL + 0.001)
        assert registry.verify(issued["token"]) is None

    def test_revoked_before_expiry_is_rejected(self, registry, clock):
        issued = registry.issue("phone")
        clock.advance(10)
        assert registry.revoke(issued["id"]) is True
        assert registry.verify(issued["token"]) is None
        assert registry.inspect(issued["token"])[0] == "revoked"

    def test_expired_and_revoked_are_distinguishable(self, registry, clock):
        expired = registry.issue("expired phone")
        revoked = registry.issue("revoked phone")
        registry.revoke(revoked["id"])
        clock.advance(self.TTL)
        assert registry.inspect(expired["token"])[0] == "expired"
        assert registry.inspect(revoked["token"])[0] == "revoked"
        assert registry.verify(expired["token"]) is None
        assert registry.verify(revoked["token"]) is None

    def test_unknown_token_is_neither(self, registry):
        assert registry.inspect("nico_" + "A" * 32) == ("unknown", None)

    def test_expiry_survives_a_restart(self, tmp_path, clock):
        registry = DeviceRegistry(
            tmp_path / "devices.db", clock=clock, ttl_seconds=self.TTL
        )
        issued = registry.issue("phone")
        registry.close()

        reopened = DeviceRegistry(
            tmp_path / "devices.db", clock=clock, ttl_seconds=self.TTL
        )
        try:
            assert reopened.verify(issued["token"])["id"] == issued["id"]
            clock.advance(self.TTL)
            assert reopened.verify(issued["token"]) is None
            assert (
                reopened.inspect(issued["token"])[1]["expires_at"]
                == (issued["expires_at"])
            )
        finally:
            reopened.close()

    def test_two_devices_keep_independent_deadlines(self, registry, clock):
        first = registry.issue("phone")
        clock.advance(600)
        second = registry.issue("tablet")
        assert first["expires_at"] != second["expires_at"]
        clock.advance(self.TTL - 600)
        assert registry.verify(first["token"]) is None
        assert registry.verify(second["token"])["id"] == second["id"]

    def test_expired_devices_are_not_counted_as_active(self, registry, clock):
        registry.issue("phone")
        registry.issue("tablet")
        assert registry.count() == 2
        clock.advance(self.TTL)
        assert registry.count() == 0
        assert registry.count(active_only=False) == 2

    def test_listing_shows_expiry_and_no_tokens(self, registry):
        issued = registry.issue("phone")
        rows = registry.list()
        assert rows[0]["expires_at"] == issued["expires_at"]
        assert rows[0]["expired"] is False
        assert "token" not in rows[0]
        assert issued["token"] not in json.dumps(rows)

    def test_configured_lifetime_is_used(self):
        from openjarvis.nico.remote import (
            DEVICE_TOKEN_TTL_SECONDS,
            device_token_ttl_seconds,
        )

        assert (
            device_token_ttl_seconds(
                SimpleNamespace(nico=SimpleNamespace(device_token_ttl_days=7))
            )
            == 7 * 24 * 3600
        )
        assert device_token_ttl_seconds(None) == DEVICE_TOKEN_TTL_SECONDS
        for broken in (0, -3, "oops", None):
            assert (
                device_token_ttl_seconds(
                    SimpleNamespace(nico=SimpleNamespace(device_token_ttl_days=broken))
                )
                == DEVICE_TOKEN_TTL_SECONDS
            )


class TestDeviceTokenRenewal:
    """C3: a device renews only itself, and rotation is atomic."""

    TTL = 3600.0

    @pytest.fixture
    def clock(self):
        return _Clock()

    @pytest.fixture
    def registry(self, tmp_path, clock):
        instance = DeviceRegistry(
            tmp_path / "devices.db", clock=clock, ttl_seconds=self.TTL
        )
        yield instance
        instance.close()

    def test_renewal_rotates_the_secret_and_keeps_the_identity(self, registry):
        issued = registry.issue("phone")
        renewed = registry.renew(issued["id"], issued["token"])
        assert renewed["token"] != issued["token"]
        assert renewed["id"] == issued["id"]
        assert renewed["created_at"] == issued["created_at"]
        assert renewed["label"] == "phone"

    def test_old_token_stops_working_after_renewal(self, registry):
        issued = registry.issue("phone")
        renewed = registry.renew(issued["id"], issued["token"])
        assert registry.verify(issued["token"]) is None
        assert registry.verify(renewed["token"])["id"] == issued["id"]

    def test_renewal_extends_the_deadline(self, registry, clock):
        issued = registry.issue("phone")
        clock.advance(1000)
        renewed = registry.renew(issued["id"], issued["token"])
        assert renewed["expires_at"] == _iso(clock.now + self.TTL)
        clock.advance(self.TTL - 1)
        assert registry.verify(renewed["token"]) is not None

    def test_a_device_cannot_renew_another_device(self, registry):
        first = registry.issue("phone")
        second = registry.issue("tablet")
        with pytest.raises(NicoRemoteError):
            registry.renew(second["id"], first["token"])

    def test_a_lost_renewal_race_changes_nothing(self, registry):
        # Two renewals with the same token: the first rotates, the second is
        # refused because its digest is no longer current. The refusal writes
        # nothing, so the device keeps the token the winner received.
        issued = registry.issue("phone")
        winner = registry.renew(issued["id"], issued["token"])
        with pytest.raises(NicoRemoteError):
            registry.renew(issued["id"], issued["token"])
        assert registry.verify(winner["token"])["id"] == issued["id"]
        assert registry.verify(issued["token"]) is None
        assert len(registry.list()) == 1

    def test_a_failed_renewal_keeps_the_working_credential(self, registry):
        first = registry.issue("phone")
        second = registry.issue("tablet")
        with pytest.raises(NicoRemoteError):
            registry.renew(second["id"], first["token"])
        assert registry.verify(first["token"])["id"] == first["id"]
        assert registry.verify(second["token"])["id"] == second["id"]

    def test_an_expired_token_cannot_renew(self, registry, clock):
        issued = registry.issue("phone")
        clock.advance(self.TTL)
        with pytest.raises(NicoRemoteError):
            registry.renew(issued["id"], issued["token"])

    def test_a_revoked_token_cannot_renew(self, registry):
        issued = registry.issue("phone")
        registry.revoke(issued["id"])
        with pytest.raises(NicoRemoteError):
            registry.renew(issued["id"], issued["token"])

    def test_an_unknown_device_id_cannot_renew(self, registry):
        issued = registry.issue("phone")
        with pytest.raises(NicoRemoteError):
            registry.renew("", issued["token"])
        assert registry.verify(issued["token"]) is not None

    def test_renewal_never_returns_a_digest(self, registry):
        import hashlib

        issued = registry.issue("phone")
        renewed = registry.renew(issued["id"], issued["token"])
        blob = json.dumps(renewed)
        assert "token_hash" not in renewed
        assert hashlib.sha256(renewed["token"].encode()).hexdigest() not in blob
        assert hashlib.sha256(issued["token"].encode()).hexdigest() not in blob

    def test_only_the_digest_is_stored_after_renewal(self, registry, tmp_path):
        import hashlib
        import sqlite3

        issued = registry.issue("phone")
        renewed = registry.renew(issued["id"], issued["token"])
        with sqlite3.connect(str(tmp_path / "devices.db")) as connection:
            stored = [
                row[0] for row in connection.execute("SELECT token_hash FROM devices")
            ]
        assert stored == [hashlib.sha256(renewed["token"].encode()).hexdigest()]
        assert renewed["token"] not in stored


class TestDeviceSchemaMigration:
    """C1: databases created before P0-2 migrate and fail closed."""

    TOKEN = "nico_" + "L" * 32

    def legacy_db(self, path):
        import hashlib
        import sqlite3

        connection = sqlite3.connect(str(path))
        connection.executescript(
            """
            CREATE TABLE devices (
                id TEXT PRIMARY KEY,
                label TEXT NOT NULL,
                token_hash TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL,
                last_seen TEXT NOT NULL DEFAULT '',
                revoked_at TEXT NOT NULL DEFAULT ''
            );
            """
        )
        connection.execute(
            "INSERT INTO devices(id, label, token_hash, created_at) VALUES(?, ?, ?, ?)",
            (
                "legacy01",
                "old phone",
                hashlib.sha256(self.TOKEN.encode()).hexdigest(),
                _iso(1_700_000_000.0),
            ),
        )
        connection.commit()
        connection.close()

    def test_migration_adds_the_column_and_keeps_the_row(self, tmp_path):
        import sqlite3

        path = tmp_path / "devices.db"
        self.legacy_db(path)
        registry = DeviceRegistry(path, clock=_Clock(), ttl_seconds=3600)
        try:
            with sqlite3.connect(str(path)) as connection:
                columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(devices)")
                }
                stored = connection.execute(
                    "SELECT id, label, expires_at FROM devices"
                ).fetchone()
            assert "expires_at" in columns
            assert stored == ("legacy01", "old phone", "")
            assert registry.count(active_only=False) == 1
        finally:
            registry.close()

    def test_a_legacy_token_requires_re_enrollment(self, tmp_path):
        path = tmp_path / "devices.db"
        self.legacy_db(path)
        registry = DeviceRegistry(path, clock=_Clock(), ttl_seconds=3600)
        try:
            assert registry.verify(self.TOKEN) is None
            assert registry.inspect(self.TOKEN)[0] == "expired"
            assert registry.list()[0]["expired"] is True
            with pytest.raises(NicoRemoteError):
                registry.renew("legacy01", self.TOKEN)
        finally:
            registry.close()

    def test_migration_is_idempotent(self, tmp_path):
        path = tmp_path / "devices.db"
        self.legacy_db(path)
        for _ in range(2):
            registry = DeviceRegistry(path, clock=_Clock(), ttl_seconds=3600)
            registry.close()
        registry = DeviceRegistry(path, clock=_Clock(), ttl_seconds=3600)
        try:
            assert registry.count(active_only=False) == 1
        finally:
            registry.close()


class TestPairingCodeLifetime:
    """C2: the owner's pairing code expires, without weakening the lockout."""

    TTL = 1800.0

    @pytest.fixture
    def clock(self):
        return _Clock()

    @pytest.fixture
    def store(self, tmp_path, clock):
        from openjarvis.nico.mobile import PairingStore

        return PairingStore(
            tmp_path / "pairing.json", clock=clock, ttl_seconds=self.TTL
        )

    def test_status_reports_the_lifetime(self, store, clock):
        code = store.pair()
        status = store.status()
        assert status["paired"] is True
        assert status["expired"] is False
        assert status["expires_at"] == _iso(clock.now + self.TTL)
        assert status["ttl_minutes"] == 30
        assert code not in json.dumps(status)

    def test_a_code_works_before_expiry(self, store, clock):
        code = store.pair()
        clock.advance(self.TTL - 1)
        assert store.verify(code) is True

    def test_a_code_expires_at_the_boundary(self, store, clock):
        from openjarvis.nico.mobile import MobilePairingExpiredError

        code = store.pair()
        clock.advance(self.TTL)
        with pytest.raises(MobilePairingExpiredError):
            store.verify(code)
        assert store.status()["expired"] is True

    def test_an_expired_code_rejects_every_value(self, store, clock):
        from openjarvis.nico.mobile import MobilePairingExpiredError

        store.pair()
        clock.advance(self.TTL + 1)
        with pytest.raises(MobilePairingExpiredError):
            store.verify("AAAA-AAAA-AAAA")

    def test_the_lockout_survives_expiry(self, tmp_path, clock):
        from openjarvis.nico.mobile import (
            MobilePairingLockedError,
            PairingStore,
        )

        store = PairingStore(tmp_path / "short.json", clock=clock, ttl_seconds=60)
        store.pair()
        for _ in range(8):
            assert store.verify("AAAA-AAAA-AAAA") is False
        clock.advance(61)  # the code is expired, the 300 s lockout is not
        with pytest.raises(MobilePairingLockedError):
            store.verify("AAAA-AAAA-AAAA")

    def test_rotation_restores_enrollment(self, store, clock):
        from openjarvis.nico.mobile import MobilePairingExpiredError

        store.pair()
        clock.advance(self.TTL + 5)
        with pytest.raises(MobilePairingExpiredError):
            store.verify("AAAA-AAAA-AAAA")
        fresh = store.pair(rotate=True)
        assert store.verify(fresh) is True
        assert store.status()["expired"] is False
        assert store.status()["expires_at"] == _iso(clock.now + self.TTL)

    def test_a_file_without_an_expiry_must_be_rotated(self, store, clock):
        import hashlib

        from openjarvis.nico.mobile import (
            MobilePairingExpiredError,
            normalize_pair_code,
        )

        code = "AAAA-BBBB-CCCC"
        store.path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "code_hash": hashlib.sha256(
                        normalize_pair_code(code).encode("ascii")
                    ).hexdigest(),
                    "created_at": _iso(clock.now - 10),
                    "label": "nico-mobile",
                }
            ),
            encoding="utf-8",
        )
        assert store.status()["expired"] is True
        # Reading the legacy file tightened it rather than trusting a
        # world-readable digest (POSIX modes; Windows has no such bits).
        if os.name != "nt":
            assert store.path.stat().st_mode & 0o777 == 0o600
        with pytest.raises(MobilePairingExpiredError):
            store.verify(code)
        store.pair(rotate=True)
        assert store.status()["expired"] is False

    @pytest.mark.skipif(os.name == "nt", reason="POSIX file modes only")
    def test_an_insecure_legacy_file_is_tightened_before_its_digest_is_read(
        self, store
    ):
        store.path.write_text(
            json.dumps({"version": 1, "code_hash": "0" * 64}), encoding="utf-8"
        )
        store.path.chmod(0o644)
        assert store.status()["paired"] is True
        assert store.path.stat().st_mode & 0o777 == 0o600

    @pytest.mark.skipif(os.name == "nt", reason="POSIX file modes only")
    def test_an_insecure_file_that_cannot_be_tightened_is_refused(
        self, store, monkeypatch
    ):
        from openjarvis.nico.mobile import NicoMobileError

        store.path.write_text(
            json.dumps({"version": 1, "code_hash": "0" * 64}), encoding="utf-8"
        )
        store.path.chmod(0o644)
        real_chmod = os.chmod

        def refuse(path, mode, *args, **kwargs):
            if str(path) == str(store.path):
                raise PermissionError("read-only mount")
            return real_chmod(path, mode, *args, **kwargs)

        monkeypatch.setattr(os, "chmod", refuse)
        with pytest.raises(NicoMobileError, match="readable by other users"):
            store.status()

    def test_the_file_holds_only_a_digest(self, store):
        code = store.pair()
        text = store.path.read_text(encoding="utf-8")
        assert code not in text
        assert store.status()["expires_at"] in text


class TestCredentialLifetimeOverHTTP:
    """C1-C4 driven through the real mobile server on a temporary database."""

    DEVICE_TTL = 3600.0
    PAIRING_TTL = 3600.0

    @pytest.fixture
    def server(self, tmp_path):
        from openjarvis.nico.mobile import NicoMobileChat, PairingStore
        from openjarvis.nico.mobile_web import create_mobile_server

        clock = _Clock()
        pairing = PairingStore(
            tmp_path / "pairing.json", clock=clock, ttl_seconds=self.PAIRING_TTL
        )
        code = pairing.pair()
        registry = DeviceRegistry(
            tmp_path / "devices.db", clock=clock, ttl_seconds=self.DEVICE_TTL
        )
        config = SimpleNamespace(
            nico=SimpleNamespace(
                assistant_name="NICO",
                mobile_max_history=5,
                mobile_allow_approvals=True,
                auto_approve_max_risk="low",
                whatsapp_enabled=False,
                whatsapp_allowlist="",
                whatsapp_accounts=[],
                mobile_db_path=str(tmp_path / "mobile.db"),
            ),
            channel=SimpleNamespace(whatsapp_baileys=None),
        )
        chat = NicoMobileChat(config, ask=lambda prompt, prior: f"echo: {prompt}")
        instance = create_mobile_server(
            chat, pairing, host="127.0.0.1", port=0, devices=registry
        )
        thread = threading.Thread(target=instance.serve_forever, daemon=True)
        thread.start()
        yield SimpleNamespace(
            server=instance,
            registry=registry,
            pairing=pairing,
            chat=chat,
            code=code,
            clock=clock,
        )
        instance.shutdown()
        instance.server_close()
        thread.join(timeout=5)
        registry.close()
        chat.close()

    @staticmethod
    def call(server, method, path, *, body=None, token=None, headers=None):
        host, port = server.server_address[:2]
        connection = http.client.HTTPConnection(str(host), int(port), timeout=5)
        request_headers = dict(headers or {})
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            request_headers.setdefault("Content-Type", "application/json")
        if token:
            request_headers["Authorization"] = f"Bearer {token}"
        try:
            connection.request(method, path, body=payload, headers=request_headers)
            response = connection.getresponse()
            text = response.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(text)
            except ValueError:
                parsed = {}
            return response.status, parsed, text
        finally:
            connection.close()

    def enroll(self, server, label="phone"):
        status, payload, _ = self.call(
            server.server,
            "POST",
            "/v1/mobile/pair",
            body={"code": server.code, "label": label},
        )
        assert status == 200, payload
        return payload

    def test_enrollment_response_carries_a_deadline(self, server):
        issued = self.enroll(server)
        assert issued["expires_at"] == _iso(server.clock.now + self.DEVICE_TTL)

    def test_expired_token_gets_a_distinct_error(self, server):
        issued = self.enroll(server)
        server.clock.advance(self.DEVICE_TTL)
        status, payload, text = self.call(
            server.server, "GET", "/v1/mobile/status", token=issued["token"]
        )
        assert status == 401
        assert payload["code"] == "expired-device"
        assert issued["token"] not in text

    def test_expired_token_cannot_renew(self, server):
        issued = self.enroll(server)
        server.clock.advance(self.DEVICE_TTL)
        status, payload, _ = self.call(
            server.server, "POST", "/v1/mobile/renew", body={}, token=issued["token"]
        )
        assert status == 401
        assert payload["code"] == "expired-device"

    def test_renewal_rotates_over_http(self, server):
        issued = self.enroll(server)
        status, renewed, text = self.call(
            server.server, "POST", "/v1/mobile/renew", body={}, token=issued["token"]
        )
        assert status == 200
        assert renewed["status"] == "renewed"
        assert renewed["device_id"] == issued["device_id"]
        assert renewed["token"] != issued["token"]
        assert issued["token"] not in text

        old, old_body, _ = self.call(
            server.server, "GET", "/v1/mobile/status", token=issued["token"]
        )
        assert (old, old_body["code"]) == (401, "bad-device")
        new, new_body, _ = self.call(
            server.server, "GET", "/v1/mobile/status", token=renewed["token"]
        )
        assert new == 200
        assert new_body["device_id"] == issued["device_id"]

    def test_renew_ignores_a_supplied_device_id(self, server):
        first = self.enroll(server, "phone")
        second = self.enroll(server, "tablet")
        status, payload, _ = self.call(
            server.server,
            "POST",
            "/v1/mobile/renew",
            body={"device_id": second["device_id"]},
            token=first["token"],
        )
        assert status == 200
        assert payload["device_id"] == first["device_id"]
        # The device named in the body kept its own token.
        survivor, survivor_body, _ = self.call(
            server.server, "GET", "/v1/mobile/status", token=second["token"]
        )
        assert survivor == 200
        assert survivor_body["device_id"] == second["device_id"]

    def test_renew_rejects_the_pairing_code(self, server):
        self.enroll(server)
        status, payload, _ = self.call(
            server.server, "POST", "/v1/mobile/renew", body={}, token=server.code
        )
        assert status == 401
        assert payload["code"] == "bad-device"

    def test_revoked_token_cannot_renew(self, server):
        issued = self.enroll(server)
        server.registry.revoke(issued["device_id"])
        status, payload, _ = self.call(
            server.server, "POST", "/v1/mobile/renew", body={}, token=issued["token"]
        )
        assert status == 401
        assert payload["code"] == "bad-device"

    def test_status_reports_the_expiry(self, server):
        issued = self.enroll(server)
        _, payload, _ = self.call(
            server.server, "GET", "/v1/mobile/status", token=issued["token"]
        )
        assert payload["device_expires_at"] == issued["expires_at"]

    def test_dashboard_includes_the_device_identity(self, server):
        issued = self.enroll(server)
        status, payload, _ = self.call(
            server.server, "GET", "/v1/mobile/dashboard", token=issued["token"]
        )
        assert status == 200
        assert payload["device_id"] == issued["device_id"]
        assert payload["device_label"] == "phone"
        assert payload["device_expires_at"] == issued["expires_at"]

    def test_expired_pairing_code_cannot_enroll(self, server):
        server.clock.advance(self.PAIRING_TTL)
        status, payload, text = self.call(
            server.server,
            "POST",
            "/v1/mobile/pair",
            body={"code": server.code, "label": "late phone"},
        )
        assert status == 401
        assert payload["code"] == "expired-code"
        assert server.registry.count(active_only=False) == 0
        assert server.code not in text

    def test_renewal_response_contains_no_digest(self, server):
        import hashlib

        issued = self.enroll(server)
        _, renewed, text = self.call(
            server.server, "POST", "/v1/mobile/renew", body={}, token=issued["token"]
        )
        digest = hashlib.sha256(renewed["token"].encode()).hexdigest()
        assert digest not in text
        assert "token_hash" not in renewed


class TestTailnetBindWatcher:
    @staticmethod
    def _report(*ips):
        return {"installed": True, "state": "Running", "ips": list(ips), "error": ""}

    def test_present_address_is_healthy(self):
        watcher = TailnetBindWatcher(
            "100.101.102.103",
            probe=lambda: self._report("100.101.102.103"),
            interval=60,
            threshold=2,
        )
        assert watcher.observe() is True
        assert watcher.triggered is False

    def test_a_changed_address_triggers_after_the_threshold(self):
        watcher = TailnetBindWatcher(
            "100.101.102.103",
            probe=lambda: self._report("100.64.0.9"),
            interval=60,
            threshold=3,
        )
        assert watcher.observe() is False
        assert watcher.observe() is False
        assert watcher.triggered is False
        assert watcher.observe() is False
        assert watcher.triggered is True
        assert watcher.last_current == "100.64.0.9"

    def test_run_requests_shutdown_once_the_address_is_lost(self):
        watcher = TailnetBindWatcher(
            "100.101.102.103",
            probe=lambda: self._report(),
            interval=1,
            threshold=1,
        )
        stop = threading.Event()
        requested = threading.Event()
        thread = threading.Thread(
            target=watcher.run, args=(stop, requested.set), daemon=True
        )
        thread.start()
        try:
            assert requested.wait(timeout=10) is True
        finally:
            stop.set()
            thread.join(timeout=5)
        assert watcher.triggered is True
        assert thread.is_alive() is False


def _diag_config(host="127.0.0.1", cert="", key="", tailscale_only=False):
    return SimpleNamespace(
        nico=SimpleNamespace(remote_tailscale_only=tailscale_only),
        server=SimpleNamespace(
            host=host,
            port=8000,
            tls_cert_file=cert,
            tls_key_file=key,
        ),
    )


def _checks(payload):
    return {check["id"]: check for check in payload["checks"]}


class TestRemoteDiagnostics:
    def test_loopback_is_reported_as_local_only(self):
        payload = remote_diagnostics(_diag_config(), report=TAILNET_REPORT, api_key="")
        checks = _checks(payload)
        assert checks["bind"]["status"] == "warn"
        assert checks["tls"]["status"] == "ok"
        assert checks["auth"]["status"] == "warn"
        assert payload["ok"] is True

    def test_missing_tailscale_fails_a_tailnet_only_setup(self):
        report = {
            "installed": False,
            "state": "not-installed",
            "ips": [],
            "error": "Tailscale is not installed.",
        }
        payload = remote_diagnostics(
            _diag_config(tailscale_only=True), report=report, api_key="oj_sk_x"
        )
        assert _checks(payload)["tailscale"]["status"] == "fail"
        assert payload["ok"] is False

    def test_certificate_must_cover_the_tailnet_address(self, tmp_path):
        made = tls.create_self_signed(
            tmp_path / "cert.pem", tmp_path / "key.pem", hosts=("localhost",)
        )
        payload = remote_diagnostics(
            _diag_config(
                host="100.101.102.103",
                cert=made["cert_file"],
                key=made["key_file"],
            ),
            report=TAILNET_REPORT,
            api_key="oj_sk_x",
        )
        checks = _checks(payload)
        assert checks["tls"]["status"] == "fail"
        assert "do not cover" in checks["tls"]["message"]
        assert payload["ok"] is False

    def test_certificate_covering_the_tailnet_address_is_ok(self, tmp_path):
        made = tls.create_self_signed(
            tmp_path / "cert.pem",
            tmp_path / "key.pem",
            hosts=("100.101.102.103", "yatin-desktop.tailnet-abc.ts.net"),
        )
        payload = remote_diagnostics(
            _diag_config(
                host="100.101.102.103",
                cert=made["cert_file"],
                key=made["key_file"],
            ),
            report=TAILNET_REPORT,
            api_key="oj_sk_x",
        )
        checks = _checks(payload)
        assert checks["tls"]["status"] == "ok"
        assert checks["bind"]["status"] == "ok"
        assert payload["url"] == "https://100.101.102.103:8000"
        assert payload["ok"] is True


class _AuthHandler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler API
        if self.path == "/health":
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")
            return
        if self.path.startswith("/v1/"):
            authorized = self.headers.get("Authorization") == "Bearer oj_sk_secret"
            self.send_response(200 if authorized else 401)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, *args):  # noqa: ANN002 - silence test output
        return


@pytest.fixture
def https_api(tmp_path):
    made = tls.create_self_signed(
        tmp_path / "cert.pem", tmp_path / "key.pem", hosts=("127.0.0.1",)
    )
    context = tls.build_context(made["cert_file"], made["key_file"])
    server = ThreadingHTTPServer(("127.0.0.1", 0), _AuthHandler)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield SimpleNamespace(port=server.server_address[1], cert=made["cert_file"])
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


class TestProbeHttpsApi:
    def test_health_authentication_and_certificate_are_verified(self, https_api):
        result = probe_https_api(
            "127.0.0.1",
            https_api.port,
            api_key="oj_sk_secret",
            cert_file=https_api.cert,
        )
        assert result["reachable"] is True
        assert result["tls_verified"] is True
        assert result["health_status"] == 200
        assert result["unauthenticated_status"] == 401
        assert result["authenticated_status"] == 200
        assert result["error"] == ""

    def test_wrong_key_is_reported_as_unauthenticated(self, https_api):
        result = probe_https_api(
            "127.0.0.1",
            https_api.port,
            api_key="oj_sk_wrong",
            cert_file=https_api.cert,
        )
        assert result["unauthenticated_status"] == 401
        assert result["authenticated_status"] == 401

    def test_untrusted_certificate_is_reported(self, https_api):
        result = probe_https_api("127.0.0.1", https_api.port)
        assert result["reachable"] is False
        assert "TLS verification failed" in result["error"]

    def test_probe_against_the_real_auth_middleware_and_tls_listener(self, tmp_path):
        import asyncio

        import uvicorn
        from fastapi import FastAPI

        from openjarvis.server.auth_middleware import AuthMiddleware
        from openjarvis.server.daemon import build_server_config

        made = tls.create_self_signed(
            tmp_path / "cert.pem", tmp_path / "key.pem", hosts=("127.0.0.1",)
        )
        app = FastAPI()
        app.add_middleware(AuthMiddleware, api_key="oj_sk_secret")

        @app.get("/health")
        def health():
            return {"status": "ok"}

        @app.get("/v1/models")
        def models():
            return {"data": []}

        async def exercise():
            context = tls.build_context(made["cert_file"], made["key_file"])
            config = build_server_config(app, host="127.0.0.1", port=0, tls=context)
            config.load()
            sock = config.bind_socket()
            server = uvicorn.Server(config)
            server.lifespan = config.lifespan_class(config)
            await server.startup(sockets=[sock])
            try:
                port = sock.getsockname()[1]
                return await asyncio.to_thread(
                    probe_https_api,
                    "127.0.0.1",
                    port,
                    api_key="oj_sk_secret",
                    cert_file=made["cert_file"],
                )
            finally:
                await server.shutdown(sockets=[sock])

        result = asyncio.run(exercise())
        assert result["tls_verified"] is True
        assert result["health_status"] == 200
        assert result["unauthenticated_status"] == 401
        assert result["authenticated_status"] == 200


def test_resolve_api_key_prefers_the_environment(monkeypatch):
    from openjarvis.server.auth_middleware import resolve_api_key

    monkeypatch.setenv("OPENJARVIS_API_KEY", "oj_sk_env")
    assert resolve_api_key(None) == "oj_sk_env"


def test_remote_diagnose_prints_checks_and_exits_nonzero(monkeypatch):
    import importlib

    from click.testing import CliRunner

    import openjarvis.nico.remote as remote_module

    remote_cmd = importlib.import_module("openjarvis.cli.remote_cmd")
    payload = {
        "ok": False,
        "checks": [{"id": "tailscale", "status": "fail", "message": "not installed"}],
        "url": "https://127.0.0.1:8000",
        "probe_host": "127.0.0.1",
        "port": 8000,
        "cert_file": "",
    }
    monkeypatch.setattr(remote_cmd, "_config", lambda: SimpleNamespace())
    monkeypatch.setattr(
        remote_module, "remote_diagnostics", lambda config: dict(payload)
    )

    result = CliRunner().invoke(remote_cmd.remote, ["diagnose"])
    assert result.exit_code == 1
    assert "[fail] tailscale: not installed" in result.output
    assert "Client URL: https://127.0.0.1:8000" in result.output
