"""Render Blueprint and container defaults stay aligned with the server.

Every image that publishes the API binds a wildcard address and serves plain
HTTP, so the CLI's explicit opt-ins (`--allow-network` and
`--allow-insecure-plaintext`) are part of the deployment contract: removing
one turns a working container into a server that refuses to start. These tests
assert both flags on every image and on the Render command.
"""

import json
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from openjarvis.cli.serve import serve

ROOT = Path(__file__).resolve().parents[2]
RENDER_BLUEPRINT = ROOT / "render.yaml"
RENDER_DOC = ROOT / "docs/deployment/render.md"
DOCKERFILE = ROOT / "deploy/docker/Dockerfile"
DOCKER_DIR = ROOT / "deploy/docker"

#: Every image that starts the API server (CPU, NVIDIA, ROCm).
SERVER_DOCKERFILES = ("Dockerfile", "Dockerfile.gpu", "Dockerfile.gpu.rocm")
#: The CLI refuses a non-loopback plaintext listener without both flags.
SECURITY_FLAGS = ("--allow-network", "--allow-insecure-plaintext")


def _service() -> dict:
    blueprint = yaml.safe_load(RENDER_BLUEPRINT.read_text(encoding="utf-8"))
    assert set(blueprint) == {"services"}
    assert len(blueprint["services"]) == 1
    return blueprint["services"][0]


def _env_vars(service: dict) -> dict[str, dict]:
    return {item["key"]: item for item in service["envVars"]}


def _docker_json_instruction(name: str, dockerfile: Path = DOCKERFILE) -> list[str]:
    prefix = f"{name} "
    instructions = [
        line.removeprefix(prefix)
        for line in dockerfile.read_text(encoding="utf-8").splitlines()
        if line.startswith(prefix)
    ]
    assert len(instructions) == 1
    value = json.loads(instructions[0])
    assert isinstance(value, list)
    assert all(isinstance(item, str) for item in value)
    return value


def _run_fake_jarvis(tmp_path: Path, argv: list[str]) -> list[str]:
    """Run an argv assembled with Docker's exec-form ENTRYPOINT semantics.

    A Python stand-in (not a ``#!/bin/sh`` script) keeps the check runnable on
    Windows as well as on Linux, while still proving the container receives
    the entrypoint and command tokens unchanged.
    """
    fake_jarvis = tmp_path / "jarvis"
    fake_jarvis.write_text(
        "import sys\nsys.stdout.write('\\0'.join(sys.argv[1:]))\n",
        encoding="utf-8",
    )
    completed = subprocess.run(
        [sys.executable, str(fake_jarvis), *argv[1:]],
        check=True,
        capture_output=True,
        text=True,
    )
    return [part for part in completed.stdout.split("\0") if part]


def test_render_selects_cloud_engine_through_the_serve_cli(tmp_path: Path) -> None:
    service = _service()
    command = service["dockerCommand"]
    assert "$" not in command
    assert "/bin/sh" not in command

    # Render replaces CMD but preserves the image's exec-form ENTRYPOINT.
    # Exercise the resulting argv without starting a real server.
    argv = [*_docker_json_instruction("ENTRYPOINT"), *shlex.split(command)]
    args = _run_fake_jarvis(tmp_path, argv)

    assert args == [
        "serve",
        "--host",
        "0.0.0.0",
        "--port",
        "10000",
        "--engine",
        "cloud",
        "--model",
        "gpt-4o-mini",
        *SECURITY_FLAGS,
    ]
    parsed = serve.make_context("serve", args[1:])
    assert parsed.params["host"] == "0.0.0.0"
    assert parsed.params["port"] == 10000
    assert parsed.params["engine_key"] == "cloud"
    assert parsed.params["model_name"] == "gpt-4o-mini"
    # Render terminates TLS at its proxy; the container itself speaks plain
    # HTTP on a wildcard address, so both explicit opt-ins must survive.
    assert parsed.params["allow_network"] is True
    assert parsed.params["allow_insecure_plaintext"] is True
    assert "OPENJARVIS_ENGINE" not in _env_vars(service)
    assert _env_vars(service)["PORT"] == {"key": "PORT", "value": "10000"}


def test_docker_and_compose_command_overrides_remain_jarvis_subcommands(
    tmp_path: Path,
) -> None:
    entrypoint = _docker_json_instruction("ENTRYPOINT")
    default_command = _docker_json_instruction("CMD")
    compose_override = [
        "serve",
        "--host",
        "0.0.0.0",
        "--port",
        "9000",
        "--model",
        "qwen3:8b",
        *SECURITY_FLAGS,
    ]

    assert entrypoint == ["jarvis"]
    assert default_command == [
        "serve",
        "--host",
        "0.0.0.0",
        "--port",
        "8000",
        *SECURITY_FLAGS,
    ]
    assert (
        _run_fake_jarvis(tmp_path, [*entrypoint, *default_command]) == default_command
    )
    assert (
        _run_fake_jarvis(tmp_path, [*entrypoint, *compose_override]) == compose_override
    )


@pytest.mark.parametrize("dockerfile", SERVER_DOCKERFILES)
def test_every_server_image_keeps_the_explicit_security_flags(
    dockerfile: str,
) -> None:
    path = DOCKER_DIR / dockerfile
    assert _docker_json_instruction("ENTRYPOINT", path) == ["jarvis"]
    command = _docker_json_instruction("CMD", path)
    assert command[:5] == ["serve", "--host", "0.0.0.0", "--port", "8000"]
    # Removing either flag would leave an image whose server refuses to start;
    # keep both, once, in every variant.
    assert [flag for flag in command if flag in SECURITY_FLAGS] == list(SECURITY_FLAGS)
    parsed = serve.make_context("serve", command[1:])
    assert parsed.params["host"] == "0.0.0.0"
    assert parsed.params["port"] == 8000
    assert parsed.params["allow_network"] is True
    assert parsed.params["allow_insecure_plaintext"] is True


@pytest.mark.parametrize(
    "compose",
    [
        "docker-compose.yml",
        "docker-compose.gpu.nvidia.yml",
        "docker-compose.gpu.rocm.yml",
    ],
)
def test_compose_files_do_not_replace_the_secure_image_command(compose: str) -> None:
    document = yaml.safe_load((DOCKER_DIR / compose).read_text(encoding="utf-8"))
    service = document["services"]["jarvis"]
    # Compose inherits the image CMD; a `command:` or `entrypoint:` here would
    # silently drop the two flags the CLI requires for this wildcard bind.
    assert "command" not in service
    assert "entrypoint" not in service


def test_render_does_not_advertise_an_unconsumed_cors_variable() -> None:
    assert "OPENJARVIS_CORS_ORIGINS" not in _env_vars(_service())


def test_render_public_bind_generates_an_api_key() -> None:
    env = _env_vars(_service())

    assert env["OPENJARVIS_API_KEY"] == {
        "key": "OPENJARVIS_API_KEY",
        "generateValue": True,
    }


def test_render_contract_requires_one_supported_cloud_provider() -> None:
    service = _service()
    env = _env_vars(service)

    assert service["runtime"] == "docker"
    assert service["dockerfilePath"] == "./deploy/docker/Dockerfile"
    assert service["healthCheckPath"] == "/health"
    assert env["OPENAI_API_KEY"] == {"key": "OPENAI_API_KEY", "sync": False}
    # Every sync:false entry is mandatory during initial Blueprint creation.
    assert [
        item["key"] for item in service["envVars"] if item.get("sync") is False
    ] == ["OPENAI_API_KEY"]


def test_render_free_tier_ephemeral_storage_is_explicitly_documented() -> None:
    service = _service()
    env = _env_vars(service)
    docs = RENDER_DOC.read_text(encoding="utf-8").lower()

    assert service["plan"] == "free"
    assert "disk" not in service
    assert env["OPENJARVIS_HOME"]["value"] == "/home/openjarvis/.openjarvis"
    assert "ephemeral" in docs
    assert "lost" in docs
    assert "persistent disk" in docs
