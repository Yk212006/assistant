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


def test_server_section_resolves_a_tls_context(tmp_path):
    result = _cert(tmp_path)
    config = JarvisConfig()
    config.server.tls_cert_file = result["cert_file"]
    config.server.tls_key_file = result["key_file"]

    context = tls.resolve_server_tls(config)
    assert context is not None
    assert context.minimum_version == ssl.TLSVersion.TLSv1_2


def test_server_section_requires_the_whole_pair(tmp_path):
    config = JarvisConfig()
    config.server.tls_cert_file = str(tmp_path / "missing.pem")
    config.server.tls_key_file = str(tmp_path / "missing.key")
    with pytest.raises(tls.TlsError, match="not found"):
        tls.resolve_server_tls(config)

    config.server.tls_key_file = ""
    with pytest.raises(tls.TlsError, match="Both"):
        tls.resolve_server_tls(config)

    config.server.tls_cert_file = ""
    assert tls.resolve_server_tls(config) is None


def test_tls_show_falls_back_to_the_server_certificate(tmp_path, monkeypatch):
    import importlib
    from types import SimpleNamespace

    from click.testing import CliRunner

    remote_cmd = importlib.import_module("openjarvis.cli.remote_cmd")
    result = _cert(tmp_path)
    config = SimpleNamespace(
        nico=SimpleNamespace(tls_cert_file=""),
        server=SimpleNamespace(tls_cert_file=result["cert_file"]),
    )
    monkeypatch.setattr(remote_cmd, "_config", lambda: config)

    invoked = CliRunner().invoke(remote_cmd.tls_show, [])
    assert invoked.exit_code == 0, invoked.output
    assert "127.0.0.1" in invoked.output


def test_config_loader_reads_the_server_tls_paths(tmp_path):
    from openjarvis.core.config import load_config

    path = tmp_path / "config.toml"
    path.write_text(
        "[server]\ntls_cert_file = \"cert.pem\"\ntls_key_file = \"key.pem\"\n",
        encoding="utf-8",
    )
    config = load_config(path=path)
    assert config.server.tls_cert_file == "cert.pem"
    assert config.server.tls_key_file == "key.pem"


def test_plain_http_is_only_allowed_on_loopback():
    for host in ("127.0.0.1", "::1", "localhost", ""):
        assert tls.is_loopback_host(host) is True
    for host in ("192.168.1.20", "0.0.0.0", "100.64.0.7", "nico.local"):
        assert tls.is_loopback_host(host) is False


def test_mobile_server_refuses_plaintext_beyond_loopback():
    class StubChat:
        pass

    chat = StubChat()
    chat.config = JarvisConfig()
    with pytest.raises(tls.TlsError, match="clear text"):
        create_mobile_server(chat, host="192.0.2.10", port=0)


def test_mobile_server_accepts_an_explicit_plaintext_override():
    class StubChat:
        pass

    chat = StubChat()
    chat.config = JarvisConfig()
    server = create_mobile_server(
        chat, host="127.0.0.1", port=0, allow_insecure_plaintext=True
    )
    try:
        assert server.origin.startswith("http://")
    finally:
        server.server_close()


def test_uvicorn_config_carries_the_server_tls_context(tmp_path):
    from openjarvis.server.daemon import build_server_config

    async def _app(scope, receive, send):  # pragma: no cover - never called
        return None

    result = _cert(tmp_path)
    context = tls.build_context(result["cert_file"], result["key_file"])
    config = build_server_config(_app, host="0.0.0.0", port=9000, tls=context)
    assert config.is_ssl is True
    assert config.ssl_context_factory is not None
    produced = config.ssl_context_factory(config, lambda: None)
    assert produced is context
    assert produced.minimum_version == ssl.TLSVersion.TLSv1_2


def test_uvicorn_config_stays_plain_without_a_certificate():
    from openjarvis.server.daemon import build_server_config

    async def _app(scope, receive, send):  # pragma: no cover - never called
        return None

    config = build_server_config(_app, host="127.0.0.1", port=9000)
    assert config.is_ssl is False
    assert config.ssl_context_factory is None


def test_https_client_rejects_the_self_signed_certificate(tmp_path):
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
        # The default context verifies the chain, so the self-signed
        # certificate must be refused rather than silently accepted.
        connection = http.client.HTTPSConnection("127.0.0.1", port, timeout=5)
        with pytest.raises(ssl.SSLError):
            connection.request("GET", "/healthz")
            connection.getresponse()
        connection.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_serve_refuses_a_plaintext_network_bind(monkeypatch):
    import importlib
    from types import SimpleNamespace

    from click.testing import CliRunner

    serve_module = importlib.import_module("openjarvis.cli.serve")

    config = SimpleNamespace(
        server=SimpleNamespace(
            host="127.0.0.1",
            port=8000,
            tls_cert_file="",
            tls_key_file="",
        )
    )
    monkeypatch.setattr(serve_module, "load_config", lambda: config)
    monkeypatch.setattr(serve_module, "inject_credentials", lambda: None)

    result = CliRunner().invoke(
        serve_module.serve, ["--host", "192.168.1.20", "--allow-network"]
    )
    assert result.exit_code != 0
    output = result.output + getattr(result, "stderr", "")
    assert "without TLS" in output
    assert output.count("Refusing to serve") >= 1


def test_serve_refuses_a_lan_bind_without_an_explicit_opt_in(monkeypatch):
    import importlib
    from types import SimpleNamespace

    from click.testing import CliRunner

    serve_module = importlib.import_module("openjarvis.cli.serve")
    config = SimpleNamespace(
        server=SimpleNamespace(
            host="127.0.0.1",
            port=8000,
            tls_cert_file="",
            tls_key_file="",
        ),
        nico=SimpleNamespace(remote_tailscale_only=False),
    )
    monkeypatch.setattr(serve_module, "load_config", lambda: config)
    monkeypatch.setattr(serve_module, "inject_credentials", lambda: None)

    result = CliRunner().invoke(serve_module.serve, ["--host", "192.168.1.20"])
    assert result.exit_code != 0
    output = result.output + getattr(result, "stderr", "")
    assert "--allow-network" in output


def _serve_config():
    from types import SimpleNamespace

    return SimpleNamespace(
        server=SimpleNamespace(
            host="127.0.0.1",
            port=8000,
            tls_cert_file="",
            tls_key_file="",
        ),
        nico=SimpleNamespace(remote_tailscale_only=False),
    )


def test_serve_binds_the_detected_tailnet_address(monkeypatch):
    import importlib

    from click.testing import CliRunner

    import openjarvis.nico.remote as remote_module

    serve_module = importlib.import_module("openjarvis.cli.serve")
    report = {
        "installed": True,
        "state": "Running",
        "hostname": "desk",
        "dns_name": "desk.tail.ts.net",
        "ips": ["100.101.102.103"],
        "error": "",
    }
    monkeypatch.setattr(serve_module, "load_config", _serve_config)
    monkeypatch.setattr(serve_module, "inject_credentials", lambda: None)
    monkeypatch.setattr(remote_module, "tailscale_report", lambda **kw: report)
    monkeypatch.setattr(
        remote_module, "find_tailscale_ipv4", lambda report=None: "100.101.102.103"
    )

    result = CliRunner().invoke(serve_module.serve, ["--tailscale"])
    assert result.exit_code != 0
    output = result.output + getattr(result, "stderr", "")
    assert "100.101.102.103" in output
    assert "without TLS" in output


def test_serve_tailscale_without_a_tailnet_is_actionable(monkeypatch):
    import importlib

    from click.testing import CliRunner

    import openjarvis.nico.remote as remote_module

    serve_module = importlib.import_module("openjarvis.cli.serve")
    report = {
        "installed": False,
        "state": "not-installed",
        "ips": [],
        "error": "Tailscale is not installed.",
    }
    monkeypatch.setattr(serve_module, "load_config", _serve_config)
    monkeypatch.setattr(serve_module, "inject_credentials", lambda: None)
    monkeypatch.setattr(remote_module, "tailscale_report", lambda **kw: report)
    monkeypatch.setattr(
        remote_module, "find_tailscale_ipv4", lambda report=None: ""
    )

    result = CliRunner().invoke(serve_module.serve, ["--tailscale"])
    assert result.exit_code != 0
    output = result.output + getattr(result, "stderr", "")
    assert "No Tailscale address was detected" in output
    assert "not installed" in output


def test_mobile_web_command_reports_a_plaintext_refusal(monkeypatch):
    from types import SimpleNamespace

    from click.testing import CliRunner

    import openjarvis.nico.mobile as mobile_module
    import openjarvis.nico.mobile_web as mobile_web_module
    import openjarvis.nico.remote as remote_module
    from openjarvis.cli import mobile_cmd as mobile_cmd_module

    config = SimpleNamespace(
        nico=SimpleNamespace(
            mobile_enabled=True,
            remote_tailscale_only=False,
            tls_cert_file="",
            tls_key_file="",
        )
    )
    monkeypatch.setattr(mobile_cmd_module, "_config", lambda: config)
    monkeypatch.setattr(
        mobile_module,
        "PairingStore",
        lambda **kwargs: SimpleNamespace(exists=lambda: True),
    )
    monkeypatch.setattr(
        mobile_module,
        "NicoMobileChat",
        lambda *args, **kwargs: SimpleNamespace(close=lambda: None),
    )
    monkeypatch.setattr(
        remote_module,
        "DeviceRegistry",
        lambda **kwargs: SimpleNamespace(count=lambda: 0, close=lambda: None),
    )

    def _refuse(*args, **kwargs):
        raise tls.TlsError(
            "Refusing plain HTTP: device tokens would travel in clear text."
        )

    monkeypatch.setattr(mobile_web_module, "create_mobile_server", _refuse)

    result = CliRunner().invoke(
        mobile_cmd_module.mobile_web,
        ["--allow-network", "--host", "192.168.1.20", "--port", "8799"],
    )
    assert result.exit_code != 0
    output = result.output + getattr(result, "stderr", "")
    assert "clear text" in output


def test_uvicorn_serves_https_with_the_built_context(tmp_path):
    """The real Uvicorn listener must speak TLS, not just hold a context."""
    import asyncio

    import uvicorn

    from openjarvis.server.daemon import build_server_config

    result = _cert(tmp_path)

    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif message["type"] == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        if scope["type"] != "http":
            return
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-length", b"2")],
            }
        )
        await send({"type": "http.response.body", "body": b"ok"})

    async def exercise():
        context = tls.build_context(result["cert_file"], result["key_file"])
        config = build_server_config(app, host="127.0.0.1", port=0, tls=context)
        config.load()
        sock = config.bind_socket()
        server = uvicorn.Server(config)
        # `serve()` normally creates the lifespan handler; startup needs it.
        server.lifespan = config.lifespan_class(config)
        await server.startup(sockets=[sock])
        port = sock.getsockname()[1]
        try:
            client = ssl.create_default_context(cafile=result["cert_file"])
            reader, writer = await asyncio.open_connection(
                "127.0.0.1", port, ssl=client, server_hostname="localhost"
            )
            writer.write(
                b"GET /healthz HTTP/1.1\r\nHost: localhost\r\n"
                b"Connection: close\r\n\r\n"
            )
            await writer.drain()
            response = await asyncio.wait_for(reader.read(), timeout=10)
            writer.close()
            assert response.startswith(b"HTTP/1.1 200")

            strict = ssl.create_default_context()
            with pytest.raises(ssl.SSLError):
                await asyncio.open_connection(
                    "127.0.0.1", port, ssl=strict, server_hostname="localhost"
                )
        finally:
            await server.shutdown(sockets=[sock])

    asyncio.run(exercise())
