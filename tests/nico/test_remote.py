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
        decision = evaluate_bind(
            "100.101.102.103", tailscale_only=True, report=report
        )
        assert decision.allowed is False
        assert "does not report" in decision.reason

    def test_tailscale_only_accepts_reported_address(self):
        report = {"installed": True, "state": "Running", "ips": ["100.101.102.103"]}
        decision = evaluate_bind(
            "100.101.102.103", tailscale_only=True, report=report
        )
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

    def test_pairing_code_still_works(self, server):
        status, payload = self.get(server.server, "/v1/mobile/status", server.code)
        assert status == 200
        assert payload["device_label"] == "pairing-code"

    def test_missing_token_is_unpaired(self, server):
        status, payload = self.get(server.server, "/v1/mobile/status", None)
        assert status == 401
        assert payload["code"] == "unpaired"
