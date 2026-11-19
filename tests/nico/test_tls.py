"""Tests for NICO's HTTPS transport for the mobile server."""

from __future__ import annotations

import http.client
import ssl
import threading

import pytest

from openjarvis.core.config import JarvisConfig
from openjarvis.nico import tls
from openjarvis.nico.mobile_web import create_mobile_server


def _cert(tmp_path):
    return tls.create_self_signed(
        tmp_path / "cert.pem",
        tmp_path / "key.pem",
        hosts=("localhost", "127.0.0.1"),
    )


def test_generate_and_describe_a_self_signed_certificate(tmp_path):
    result = _cert(tmp_path)
    info = tls.describe_certificate(result["cert_file"])
    assert info["self_signed"] is True
    assert "127.0.0.1" in info["hosts"]
    assert "localhost" in info["hosts"]


def test_generation_refuses_to_overwrite_without_force(tmp_path):
    _cert(tmp_path)
    with pytest.raises(tls.TlsError, match="already exists"):
        tls.create_self_signed(tmp_path / "cert.pem", tmp_path / "key.pem")


def test_build_context_loads_the_pair(tmp_path):
    result = _cert(tmp_path)
    context = tls.build_context(result["cert_file"], result["key_file"])
    assert context.minimum_version == ssl.TLSVersion.TLSv1_2


def test_missing_or_partial_configuration_is_refused(tmp_path):
    config = JarvisConfig()
    config.nico.tls_cert_file = str(tmp_path / "missing.pem")
    config.nico.tls_key_file = str(tmp_path / "missing.key")
    with pytest.raises(tls.TlsError, match="not found"):
        tls.resolve_config_tls(config)

    config.nico.tls_key_file = ""
    with pytest.raises(tls.TlsError, match="Both"):
        tls.resolve_config_tls(config)


def test_mobile_server_serves_https_end_to_end(tmp_path):
    result = _cert(tmp_path)
    config = JarvisConfig()
    config.nico.enabled = True
    config.nico.tls_cert_file = result["cert_file"]
    config.nico.tls_key_file = result["key_file"]

    class StubChat:
        pass

    chat = StubChat()
    chat.config = config
    server = create_mobile_server(chat, host="127.0.0.1", port=0)
    assert server.origin.startswith("https://")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        context = ssl._create_unverified_context()
        connection = http.client.HTTPSConnection(
            "127.0.0.1", port, context=context, timeout=5
        )
        connection.request("GET", "/healthz")
        response = connection.getresponse()
        body = response.read().decode("utf-8")
        connection.close()
        assert response.status == 200
        assert "nico-mobile" in body
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
