"""Tests for remote bind policy, Tailscale discovery and device tokens."""

from __future__ import annotations

import http.client
import json
import os
import threading
from types import SimpleNamespace
from typing import Any, Dict

import pytest

from openjarvis.nico.remote import (
    DeviceRegistry,
    NicoRemoteError,
    evaluate_bind,
    find_tailscale_ipv4,
    is_tailscale_address,
    remote_status,
    tailscale_report,
)

TAILSCALE_JSON = {
    "BackendState": "Running",
    "Self": {
        "HostName": "yatin-desktop",
        "TailscaleIPs": ["100.101.102.103", "fd7a:115c:a1e0::1"],
    },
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
