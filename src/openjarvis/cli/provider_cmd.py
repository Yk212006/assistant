"""``nico provider`` — diagnose and safely repair the model provider."""

from __future__ import annotations

import json
from typing import Any

import click


def _config() -> Any:
    from openjarvis.core.config import load_config

    return load_config()


@click.group("provider")
def provider() -> None:
    """Check the configured model engine and repair it safely."""


@provider.command("status")
@click.option("--json", "as_json", is_flag=True)
def provider_status(as_json: bool) -> None:
    """Report engine reachability, models and configuration problems."""
    from openjarvis.nico.provider import report

    result = report(_config())
    if as_json:
        click.echo(json.dumps(result, indent=2))
        return
    click.echo(f"Config:   {result['config_path']}")
    click.echo(f"Engine:   {result['engine']} ({result['engine_kind']})")
    if result["host"]:
        click.echo(f"Host:     {result['host']}")
    if result["reachable"] is not None:
        click.echo(f"Reachable:{' yes' if result['reachable'] else ' no'}")
    click.echo(f"Model:    {result['selected_model'] or '(none)'}")
    if result["installed_models"]:
        click.echo("Installed:")
        for name in result["installed_models"]:
            click.echo(f"  {name}")
    if result["healthy"]:
        click.echo("Status:   healthy")
        return
    click.echo("Issues:", err=True)
    for issue in result["issues"]:
        click.echo(f"  - {issue}", err=True)
    if result["suggestions"]:
        click.echo("Suggestions:", err=True)
        for suggestion in result["suggestions"]:
            click.echo(f"  - {suggestion}", err=True)
    raise SystemExit(1)


@provider.command("repair")
@click.option("--model", default="qwen2.5:3b", show_default=True)
@click.option("--host", default="http://localhost:11434", show_default=True)
@click.option(
    "--apply",
    is_flag=True,
    help="Write the change (a timestamped backup is kept).",
)
def provider_repair(model: str, host: str, apply: bool) -> None:
    """Switch the configuration to a reachable Ollama engine."""
    from openjarvis.nico.provider import NicoProviderError, repair

    try:
        result = repair(model=model, host=host, apply=apply)
    except NicoProviderError as exc:
        raise click.ClickException(str(exc)) from exc
    if not result["applied"]:
        click.echo("Dry run; nothing was written. Planned changes:")
        click.echo(json.dumps(result["changes"], indent=2))
        click.echo("Re-run with --apply to write the configuration.")
        return
    click.echo(f"Updated {result['path']}")
    if result["backup"]:
        click.echo(f"Previous configuration kept at {result['backup']}")
    click.echo(
        "NICO will not switch providers again on its own. "
        "Run `nico provider status` to confirm."
    )


__all__ = ["provider"]
