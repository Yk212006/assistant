"""Command-line interface for OpenJarvis (Click-based)."""

from __future__ import annotations

import sys

import click

import openjarvis
from openjarvis.cli.scan_cmd import scan


def _invoked_command(argv: list[str]) -> str:
    """Return the first positional CLI token after global flags."""
    for arg in argv:
        if arg.startswith("-"):
            continue
        return arg
    return ""


# A data-boundary scan must be able to diagnose an invalid OPENJARVIS_HOME.
# Importing the rest of the CLI eagerly would import core.config and resolve that
# path before the scan can turn the failure into a finding.
_DATA_BOUNDARY_BOOTSTRAP = (
    _invoked_command(sys.argv[1:]) == "scan" and "--data-boundaries" in sys.argv[1:]
)


def _should_skip_update_check(ctx: click.Context, argv: list[str]) -> bool:
    """Return true for commands whose diagnostics should remain local-only."""
    if "--research" in argv:
        return True
    return ctx.invoked_subcommand == "scan" and "--data-boundaries" in argv


def _cli_help() -> str:
    from openjarvis.nico.identity import is_nico_identity

    if is_nico_identity():
        return "NICO — your personal AI assistant, running on your own hardware"
    return "OpenJarvis — modular AI assistant backend"


def _prog_name() -> str:
    from openjarvis.nico.identity import is_nico_identity

    return "nico" if is_nico_identity() else "jarvis"


@click.group(help=_cli_help(), invoke_without_command=True)
@click.version_option(version=openjarvis.__version__, prog_name=_prog_name())
@click.option("--verbose", is_flag=True, default=False, help="Enable debug logging")
@click.option("--quiet", is_flag=True, default=False, help="Suppress non-error output")
@click.option(
    "--pick-model",
    "pick_model_bare",
    is_flag=True,
    default=False,
    help=(
        "Bare ``jarvis``: force interactive model list "
        "(overrides JARVIS_SKIP_MODEL_PICK)."
    ),
)
@click.pass_context
def cli(ctx: click.Context, verbose: bool, quiet: bool, pick_model_bare: bool) -> None:
    """Top-level CLI group."""
    from openjarvis.cli.log_config import setup_logging

    ctx.ensure_object(dict)
    ctx.obj["verbose"] = verbose
    ctx.obj["quiet"] = quiet
    ctx.obj["pick_model_bare"] = pick_model_bare
    setup_logging(verbose=verbose, quiet=quiet)

    # Check for updates on interactive commands. The banner is noise in
    # demo recordings of ``jarvis ask --research``, so skip it whenever
    # the research flag is in argv (cheap argv sniff — Click hasn't
    # parsed the subcommand's args yet at this point). Also skip
    # ``jarvis scan --data-boundaries`` because it is intended to be a
    # local application-data diagnostic with no outbound calls.
    import sys

    skip_update_check = _should_skip_update_check(ctx, sys.argv[1:])
    if not quiet and ctx.invoked_subcommand and not skip_update_check:
        import threading

        from openjarvis.cli._version_check import check_for_updates

        # Run the PyPI version poll off the hot path: on a cache miss it does
        # a blocking urlopen (up to 3s) that otherwise delays every command,
        # notably `jarvis serve` startup (#263). It's best-effort and never
        # raises, and the nudge prints to stderr, so a daemon thread is safe —
        # for long-lived commands (serve) it finishes; for short commands that
        # exit first, the check is simply skipped this run (same as a miss).
        threading.Thread(
            target=check_for_updates,
            args=(ctx.invoked_subcommand,),
            daemon=True,
        ).start()

    # First-run guard — routes bare `jarvis` to chat or init.
    if ctx.invoked_subcommand is None:
        from openjarvis.cli._first_run import check_and_route

        check_and_route(ctx)


cli.add_command(scan, "scan")
if not _DATA_BOUNDARY_BOOTSTRAP:
    from openjarvis.cli._bootstrap import bootstrap_cmd
    from openjarvis.cli.add_cmd import add
    from openjarvis.cli.agent_cmd import agent
    from openjarvis.cli.ask import ask
    from openjarvis.cli.audit_cmd import audit as nico_audit
    from openjarvis.cli.autonomy_cmd import autonomy as nico_autonomy
    from openjarvis.cli.backup_cmd import backup as nico_backup
    from openjarvis.cli.bench_cmd import bench
    from openjarvis.cli.channel_cmd import channel
    from openjarvis.cli.channels_cmd import channels
    from openjarvis.cli.chat_cmd import chat
    from openjarvis.cli.compose_cmd import compose
    from openjarvis.cli.config_cmd import config
    from openjarvis.cli.connect_cmd import connect
    from openjarvis.cli.daemon_cmd import restart, start, status, stop
    from openjarvis.cli.digest_cmd import digest
    from openjarvis.cli.doctor_cmd import doctor
    from openjarvis.cli.eval_cmd import eval_group
    from openjarvis.cli.feedback_cmd import feedback_group
    from openjarvis.cli.gateway_cmd import gateway
    from openjarvis.cli.github_cmd import github as nico_github
    from openjarvis.cli.google_cmd import google
    from openjarvis.cli.gui_cmd import gui
    from openjarvis.cli.home_cmd import home as nico_home
    from openjarvis.cli.host_cmd import host
    from openjarvis.cli.init_cmd import init
    from openjarvis.cli.install_cmd import install as nico_install
    from openjarvis.cli.memory_cmd import memory
    from openjarvis.cli.mine_cmd import mine
    from openjarvis.cli.mobile_cmd import mobile as nico_mobile
    from openjarvis.cli.model import model
    from openjarvis.cli.operators_cmd import operators
    from openjarvis.cli.optimize_cmd import optimize_group
    from openjarvis.cli.pearl_cmd import pearl
    from openjarvis.cli.quickstart_cmd import quickstart
    from openjarvis.cli.registry_cmd import registry
    from openjarvis.cli.remote_cmd import remote as nico_remote
    from openjarvis.cli.scheduler_cmd import scheduler
    from openjarvis.cli.self_update_cmd import self_update
    from openjarvis.cli.serve import serve
    from openjarvis.cli.shop_cmd import shop as nico_shop
    from openjarvis.cli.skill_cmd import skill
    from openjarvis.cli.systemd_cmd import systemd as nico_systemd
    from openjarvis.cli.telemetry_cmd import telemetry
    from openjarvis.cli.tool_cmd import tool
    from openjarvis.cli.vault_cmd import vault
    from openjarvis.cli.web_cmd import web
    from openjarvis.cli.whatsapp_cmd import whatsapp as nico_whatsapp
    from openjarvis.cli.workflow_cmd import workflow

    cli.add_command(init, "init")
    cli.add_command(ask, "ask")
    cli.add_command(chat, "chat")
    cli.add_command(serve, "serve")
    cli.add_command(model, "model")
    cli.add_command(memory, "memory")
    cli.add_command(mine, "mine")
    cli.add_command(pearl, "pearl")
    cli.add_command(telemetry, "telemetry")
    cli.add_command(bench, "bench")
    cli.add_command(channel, "channel")
    cli.add_command(channels, "channels")
    cli.add_command(scheduler, "scheduler")
    cli.add_command(doctor, "doctor")
    cli.add_command(agent, "agents")
    cli.add_command(workflow, "workflow")
    cli.add_command(skill, "skill")
    cli.add_command(start, "start")
    cli.add_command(stop, "stop")
    cli.add_command(restart, "restart")
    cli.add_command(status, "status")
    cli.add_command(vault, "vault")
    cli.add_command(add, "add")
    cli.add_command(operators, "operators")
    cli.add_command(eval_group, "eval")
    cli.add_command(host, "host")
    cli.add_command(quickstart, "quickstart")
    cli.add_command(optimize_group, "optimize")
    cli.add_command(feedback_group, "feedback")
    cli.add_command(compose, "compose")
    cli.add_command(gateway, "gateway")
    cli.add_command(gui, "gui")
    cli.add_command(tool, "tool")
    cli.add_command(web, "web")
    cli.add_command(google, "google")
    cli.add_command(nico_github, "github")
    cli.add_command(nico_whatsapp, "whatsapp")
    cli.add_command(nico_home, "home")
    cli.add_command(nico_shop, "shop")
    cli.add_command(nico_autonomy, "autonomy")
    cli.add_command(nico_audit, "audit")
    cli.add_command(nico_install, "install")
    cli.add_command(nico_mobile, "mobile")
    cli.add_command(nico_remote, "remote")
    cli.add_command(nico_backup, "backup")
    cli.add_command(nico_systemd, "systemd")
    cli.add_command(registry, "registry")
    cli.add_command(config, "config")
    cli.add_command(connect, "connect")
    cli.add_command(digest, "digest")

    # NICO identity commands. Registered on the shared group so both the
    # `nico` and `jarvis` entry points expose them.
    from openjarvis.cli.briefing_cmd import briefing as nico_briefing
    from openjarvis.cli.desktop_cmd import desktop as nico_desktop
    from openjarvis.cli.power_cmd import power as nico_power
    from openjarvis.cli.provider_cmd import provider as nico_provider
    from openjarvis.cli.roles_cmd import roles as nico_roles
    from openjarvis.cli.watchdog_cmd import watchdog as nico_watchdog
    from openjarvis.nico.cli import about as nico_about
    from openjarvis.nico.cli import health as nico_health
    from openjarvis.nico.cli import permissions as nico_permissions
    from openjarvis.nico.cli import plan as nico_plan
    from openjarvis.nico.cli import resources as nico_resources
    from openjarvis.nico.cli import voice as nico_voice

    cli.add_command(nico_health, "health")
    cli.add_command(nico_permissions, "permissions")
    cli.add_command(nico_about, "about")
    cli.add_command(nico_resources, "resources")
    cli.add_command(nico_voice, "voice")
    cli.add_command(nico_plan, "plan")
    cli.add_command(nico_desktop, "desktop")
    cli.add_command(nico_briefing, "briefing")
    cli.add_command(nico_roles, "roles")
    cli.add_command(nico_power, "power")
    cli.add_command(nico_provider, "provider")
    cli.add_command(nico_watchdog, "watchdog")

    # Deep Research setup pulls the ingestion pipeline (embeddings/numpy). Guard
    # it so an import-time dependency failure cannot take down the whole CLI.
    try:
        from openjarvis.cli.deep_research_setup_cmd import deep_research_setup

        cli.add_command(deep_research_setup, "deep-research-setup")
        cli.add_command(deep_research_setup, "research")
    except Exception as _dr_exc:
        import logging as _logging

        _logging.getLogger(__name__).debug(
            "deep-research command unavailable: %s", _dr_exc
        )
    cli.add_command(self_update, "self-update")
    cli.add_command(bootstrap_cmd, "_bootstrap")

    # Gateway CLI commands (lazy import to avoid pulling starlette)
    try:
        from openjarvis.cli.auth_cmd import auth

        cli.add_command(auth, "auth")
    except ImportError:
        pass

    try:
        from openjarvis.cli.tunnel_cmd import tunnel

        cli.add_command(tunnel, "tunnel")
    except ImportError:
        pass


def main(prog_name: str | None = None) -> None:
    """Entry point registered as the ``jarvis`` and ``nico`` console scripts."""
    import sys

    if sys.platform == "win32":
        for _stream in (sys.stdout, sys.stderr):
            if hasattr(_stream, "reconfigure"):
                try:
                    _stream.reconfigure(encoding="utf-8", errors="replace")
                except (AttributeError, OSError):
                    pass
    if prog_name:
        cli(prog_name=prog_name)
    else:
        cli()


__all__ = ["cli", "main"]
