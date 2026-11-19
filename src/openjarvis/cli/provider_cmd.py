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


@provider.command("select")
@click.option(
    "--task",
    type=click.Choice(["low", "medium", "high"]),
    default="medium",
    show_default=True,
)
@click.option("--prompt-chars", type=int, default=0, show_default=True)
@click.option("--concurrent", type=click.IntRange(1, 8), default=1, show_default=True)
@click.option(
    "--preferred",
    multiple=True,
    help="Model id to prefer; repeatable.",
)
@click.option("--json", "as_json", is_flag=True)
def provider_select(
    task: str,
    prompt_chars: int,
    concurrent: int,
    preferred: tuple,
    as_json: bool,
) -> None:
    """Choose the best installed local model for a task (never switches)."""
    from openjarvis.nico.model_select import (
        ModelSelectionError,
        explain,
        select,
    )
    from openjarvis.nico.models import NicoModelManager
    from openjarvis.nico.resources import ResourceMonitor

    config = _config()
    monitor = ResourceMonitor(config)
    try:
        choice = select(
            NicoModelManager(config).statuses(),
            task=task,
            prompt_chars=prompt_chars,
            concurrent_tasks=concurrent,
            preferred=preferred,
            resources=monitor.evaluate(),
        )
    except ModelSelectionError as exc:
        raise click.ClickException(str(exc)) from exc
    if as_json:
        click.echo(json.dumps(choice.to_dict(), indent=2))
        return
    click.echo(explain(choice))
    click.echo("NICO did not switch models; run `nico model use <model>` to apply.")


@provider.command("resources")
@click.option("--json", "as_json", is_flag=True)
def provider_resources(as_json: bool) -> None:
    """Sample CPU, RAM, disk and VRAM against the configured thresholds."""
    from openjarvis.nico.resources import ResourceMonitor

    state = ResourceMonitor(_config()).evaluate()
    if as_json:
        click.echo(json.dumps(state.to_dict(), indent=2))
        return
    sample = state.sample
    click.echo(f"Level: {state.level}")
    if sample is not None:
        click.echo(
            f"CPU:   {sample.cpu_percent:.0f}%   "
            f"RAM: {sample.ram_percent:.0f}% "
            f"({sample.ram_used_mb:.0f}/{sample.ram_total_mb:.0f} MB)"
        )
        click.echo(
            f"Disk:  {sample.disk_percent:.0f}% ({sample.disk_free_gb:.1f} GB free)"
        )
        if sample.vram_total_mb:
            click.echo(
                f"VRAM:  {sample.vram_used_mb:.0f}/{sample.vram_total_mb:.0f} MB"
            )
    for reason in state.reasons:
        click.echo(f"- {reason}")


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
