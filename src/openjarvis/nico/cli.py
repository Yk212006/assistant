"""NICO command-line surface.

These are the NICO-specific commands (``health``, ``about``, ``permissions``).
They are registered on the existing OpenJarvis Click group, so both ``nico
health`` and ``jarvis health`` work, and every existing OpenJarvis subcommand
stays available under both names.
"""

from __future__ import annotations

import json
import time
from typing import Any, Optional

import click


def _active_config() -> Any:
    from openjarvis.core.config import load_config
    from openjarvis.nico.profile import NicoConfigurationError

    try:
        return load_config()
    except NicoConfigurationError as exc:
        # A configuration that NICO refuses must read as a clear message, not
        # a traceback that looks like a crash.
        raise click.ClickException(str(exc)) from exc


def _active_gateway(config: Optional[Any] = None) -> Any:
    """Return the installed gateway, installing one from config if needed."""
    from openjarvis.security.permission_gateway import (
        gateway_from_config,
        get_default_gateway,
        install_default_gateway,
    )

    gateway = get_default_gateway()
    if gateway is not None:
        return gateway
    cfg = config if config is not None else _active_config()
    try:
        from openjarvis.nico.profile import _build_audit_logger

        audit_logger = _build_audit_logger(cfg)
    except Exception:
        audit_logger = None
    gateway = gateway_from_config(cfg, audit_logger=audit_logger)
    install_default_gateway(gateway)
    return gateway


@click.command("health")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
@click.option(
    "--no-network",
    is_flag=True,
    default=False,
    help="Skip the live Ollama probe.",
)
@click.pass_context
def health(ctx: click.Context, as_json: bool, no_network: bool) -> None:
    """Check NICO's configuration, local model, gateway and storage."""
    from openjarvis.nico.health import FAIL, OK, SKIPPED, WARN, run_health_checks

    config = _active_config()
    # A health run must report a missing gateway, not silently install one.
    report = run_health_checks(config, probe_network=not no_network)
    if as_json:
        click.echo(report.to_json())
    else:
        marks = {OK: "ok", WARN: "warn", FAIL: "FAIL", SKIPPED: "skip"}
        for check in report.checks:
            mark = marks.get(check.status, check.status)
            click.echo(f"[{mark:>4}] {check.name}: {check.detail}")
        summary = report.summary()
        click.echo(
            f"\n{summary['ok']} ok, {summary['warn']} warning(s), "
            f"{summary['fail']} failure(s), {summary['skipped']} skipped"
        )
    if not report.ok:
        ctx.exit(1)


@click.command("resources")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
@click.option(
    "--tasks/--no-tasks",
    "tasks",
    default=True,
    show_default=True,
    help="Include the scheduled task queues.",
)
def resources(as_json: bool, tasks: bool) -> None:
    """Show resource pressure, admission decisions and model residency."""
    from openjarvis.nico.diagnostics import render, resource_diagnostics

    report = resource_diagnostics(_active_config(), include_tasks=tasks)
    if as_json:
        click.echo(json.dumps(report, indent=2))
        return
    click.echo(render(report))


@click.command("about")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def about(as_json: bool) -> None:
    """Show the NICO identity and the OpenJarvis foundation version."""
    import openjarvis
    from openjarvis.nico.identity import FOUNDATION_NAME, PRODUCT_TAGLINE
    from openjarvis.nico.profile import describe_identity

    identity = describe_identity(_active_config())
    payload = {
        "assistant": identity["assistant"],
        "tagline": PRODUCT_TAGLINE,
        "foundation": FOUNDATION_NAME,
        "foundation_version": openjarvis.__version__,
        "engine": identity["engine"],
        "model": identity["model"],
        "local_only": identity["local_only"],
        "voice": identity["voice"],
        "wake_word": identity["wake_word"],
        "profile_enabled": identity["enabled"],
    }
    if as_json:
        click.echo(json.dumps(payload, indent=2))
        return
    click.echo(f"{payload['assistant']} — {payload['tagline']}")
    click.echo(f"Foundation: {payload['foundation']} {payload['foundation_version']}")
    click.echo(
        f"Inference: {payload['engine'] or 'unset'} / {payload['model'] or 'unset'}"
        f" ({'local-only' if payload['local_only'] else 'cloud allowed'})"
    )
    voice = payload["voice"] or "unset"
    wake = payload["wake_word"] or "unset"
    click.echo(f"Voice: {voice} · wake word: {wake}")
    state = "enabled" if payload["profile_enabled"] else "disabled"
    click.echo(f"NICO profile: {state}")


@click.command("voice")
@click.option(
    "--devices",
    is_flag=True,
    help="List the real microphones and speakers, then exit.",
)
@click.option(
    "--push-to-talk",
    is_flag=True,
    help=(
        "Start each request with [nico] push_to_talk_hotkey instead of the wake word."
    ),
)
@click.option(
    "--global-hotkey",
    is_flag=True,
    help=(
        "Register push_to_talk_hotkey with Windows so it works from any "
        "window (needs --push-to-talk)."
    ),
)
@click.option("--once", is_flag=True, help="Handle a single request, then exit.")
@click.option(
    "--no-wake-word",
    is_flag=True,
    help="Act on any recorded speech without requiring the wake word.",
)
@click.option(
    "--no-speak",
    is_flag=True,
    help="Answer on screen without speaking the reply.",
)
@click.pass_context
def voice(
    ctx: click.Context,
    devices: bool,
    push_to_talk: bool,
    global_hotkey: bool,
    once: bool,
    no_wake_word: bool,
    no_speak: bool,
) -> None:
    """Talk to NICO: local speech in, local speech out.

    By default NICO waits for ``[nico] wake_word`` in each recorded request.
    Push-to-talk (``--push-to-talk``) replaces it with the configured hotkey in
    this terminal; ``--global-hotkey`` registers that chord with Windows
    instead, so it also works while another window has focus. Both paths speak
    the reply with the local backend; a local-first NICO refuses a cloud voice
    instead of uploading it.
    """
    from openjarvis.nico.voice import NicoVoiceError, audio_devices

    config = _active_config()

    if devices:
        try:
            listing = audio_devices()
        except NicoVoiceError as exc:
            raise click.ClickException(str(exc)) from exc
        inputs = listing["input"]
        outputs = listing["output"]
        click.echo(f"Microphones ({len(inputs)}):")
        for device in inputs:
            click.echo(f"  {device.label('input')}")
        click.echo(f"Speakers ({len(outputs)}):")
        for device in outputs:
            click.echo(f"  {device.label('output')}")
        return

    if global_hotkey and not push_to_talk:
        raise click.ClickException(
            "--global-hotkey needs --push-to-talk: it changes how the same "
            "chord is read, it does not enable push-to-talk on its own."
        )
    if no_wake_word:
        config.nico.wake_word_required = False

    from openjarvis.nico.voice_session import run_voice_session

    code = run_voice_session(
        config,
        push_to_talk=push_to_talk,
        global_hotkey=global_hotkey,
        once=once,
        speak_replies=not no_speak,
    )
    ctx.exit(code)


@click.group("permissions")
def permissions() -> None:
    """Inspect and answer NICO permission requests."""


@permissions.command("pending")
def permissions_pending() -> None:
    """List actions waiting for approval."""
    from openjarvis.security.permission_gateway import get_default_gateway

    gateway = get_default_gateway() or _active_gateway()
    pending = gateway.pending()
    if not pending:
        click.echo("No pending approval requests.")
        return
    now = time.time()
    for record in pending:
        remaining = max(0, int(record.expires_at - now))
        click.echo(
            f"{record.id}  {record.risk.label:<8} {record.tool}"
            f"  agent={record.agent_id or '-'}  expires_in={remaining}s"
        )
        click.echo(f"    args: {record.params_preview}")


@permissions.command("approve")
@click.argument("approval_id")
@click.option("--code", default="", help="Confirmation code for critical actions.")
@click.option("--remember", is_flag=True, help="Remember this approval.")
@click.option("--by", default="local-user", help="Approver identity.")
def permissions_approve(approval_id: str, code: str, remember: bool, by: str) -> None:
    """Approve one pending action (single use)."""
    gateway = _active_gateway()
    try:
        record = gateway.approve(
            approval_id, decided_by=by, confirmation=code, remember=remember
        )
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Approved {record.id} ({record.tool}, {record.risk.label}).")


@permissions.command("deny")
@click.argument("approval_id")
@click.option("--remember", is_flag=True, help="Remember this denial.")
@click.option("--by", default="local-user", help="Approver identity.")
def permissions_deny(approval_id: str, remember: bool, by: str) -> None:
    """Deny one pending action."""
    gateway = _active_gateway()
    try:
        record = gateway.deny(approval_id, decided_by=by, remember=remember)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Denied {record.id} ({record.tool}).")


@permissions.command("revoke")
@click.argument("scope")
@click.option("--reason", default="", help="Why this scope is revoked.")
def permissions_revoke(scope: str, reason: str) -> None:
    """Revoke a scope, e.g. 'tool:shell_exec' or 'agent:orchestrator'."""
    gateway = _active_gateway()
    gateway.revoke(scope, reason)
    click.echo(f"Revoked {scope}.")


@permissions.command("rules")
def permissions_rules() -> None:
    """List standing approvals and denials."""
    gateway = _active_gateway()
    rules = gateway.store.list_rules()
    revoked = gateway.store.list_revocations()
    if not rules and not revoked:
        click.echo("No standing rules or revocations.")
        return
    for scope, decision in rules:
        click.echo(f"{decision:<6} {scope}")
    for scope in revoked:
        click.echo(f"revoked {scope}")


@permissions.command("history")
@click.option("--limit", default=20, show_default=True)
def permissions_history(limit: int) -> None:
    """Show recent approval requests and their outcomes."""
    gateway = _active_gateway()
    for record in gateway.store.list_recent(limit=limit):
        click.echo(
            f"{record.id}  {record.status:<9} {record.risk.label:<8} {record.tool}"
            f"  agent={record.agent_id or '-'}"
        )


def main() -> None:
    """Entry point for the ``nico`` console script."""
    from openjarvis.nico.identity import activate_identity
    from openjarvis.nico.profile import NicoConfigurationError

    activate_identity()
    from openjarvis.cli import main as jarvis_main

    try:
        jarvis_main(prog_name="nico")
    except NicoConfigurationError as exc:
        raise SystemExit(f"NICO configuration error: {exc}") from exc


# ---------------------------------------------------------------------------
# Plan: decompose a goal and run multi-step work
# ---------------------------------------------------------------------------

#: Tools a plan may name, with the class that implements each. Deliberately a
#: small, local, low-risk set: anything else has to be added here on purpose
#: rather than being reachable because a model hallucinated its name. The class
#: is named so this can re-register a tool instead of depending on the package
#: import side effect having run in this process.
PLAN_TOOL_CLASSES = {
    "think": ("openjarvis.tools.think", "ThinkTool"),
    "calculator": ("openjarvis.tools.calculator", "CalculatorTool"),
    "file_read": ("openjarvis.tools.file_read", "FileReadTool"),
    "memory_manage": ("openjarvis.tools.memory_manage", "MemoryManageTool"),
    "web_search": ("openjarvis.tools.web_search", "WebSearchTool"),
}
PLAN_TOOLS = tuple(PLAN_TOOL_CLASSES)


def _ensure_tool(name: str) -> bool:
    """Return whether *name* is registered, registering it if it is known."""
    import importlib

    from openjarvis.core.registry import ToolRegistry

    module_name, class_name = PLAN_TOOL_CLASSES[name]
    try:
        module = importlib.import_module(module_name)
    except ImportError:
        return False
    if not ToolRegistry.contains(name):
        ToolRegistry.register_value(name, getattr(module, class_name))
    return True


@click.group("plan")
def plan() -> None:
    """Decompose a goal into steps and run them in dependency order."""


def _confirm_step(prompt: str) -> bool:
    """Gateway confirmation prompt for a single tool call."""
    return bool(click.confirm(prompt, default=False))


def _plan_executor(config: Any) -> Any:
    """A real ToolExecutor with the permission gateway installed."""
    from openjarvis.core.registry import ToolRegistry
    from openjarvis.nico.scheduler import resolve_gateway
    from openjarvis.tools._paths import file_tool_kwargs
    from openjarvis.tools._stubs import ToolExecutor

    # The planner must not run ungated, so a missing gateway is an error here.
    resolve_gateway(config)
    tools = []
    for name in PLAN_TOOLS:
        if not _ensure_tool(name):
            continue
        kwargs = (
            file_tool_kwargs(name, config)
            if name in {"file_read", "file_write"}
            else {}
        )
        try:
            tools.append(ToolRegistry.create(name, **kwargs))
        except Exception as exc:  # pragma: no cover - a broken tool install
            raise click.ClickException(f"Could not build tool {name!r}: {exc}") from exc
    if not tools:
        raise click.ClickException("No plan tools are registered on this install.")
    return ToolExecutor(tools, interactive=True, confirm_callback=_confirm_step)


def _tool_dispatch(executor: Any) -> Any:
    import json as json_module
    import uuid

    from openjarvis.core.types import ToolCall

    def dispatch(tool_name: str, params: dict) -> Any:
        call = ToolCall(
            id=f"plan-{uuid.uuid4().hex[:8]}",
            name=tool_name,
            arguments=json_module.dumps(params),
        )
        return executor.execute(call)

    return dispatch


def _describe_tools(executor: Any) -> str:
    """One line per tool with its parameter names, for the plan prompt.

    Without this the model invents its own parameter names and every step
    fails validation inside the tool.
    """
    lines = []
    for spec in sorted(executor.available_tools(), key=lambda item: item.name):
        if spec.name not in PLAN_TOOLS:
            continue
        properties = spec.parameters.get("properties") or {}
        required = set(spec.parameters.get("required") or ())
        params = ", ".join(
            name if name in required else f"{name}?" for name in properties
        )
        lines.append(f"- {spec.name}({params})")
    return "\n".join(lines)


def _model_ask(config: Any) -> Any:
    """A one-shot local-model call used to decompose a goal."""

    def ask(prompt: str) -> str:
        from openjarvis.core.types import Message, Role
        from openjarvis.engine import get_engine
        from openjarvis.intelligence import register_builtin_models

        register_builtin_models()
        resolved = get_engine(config, None)
        if resolved is None:
            raise click.ClickException(
                "No local engine is available to decompose the goal; start "
                "Ollama, or pass a plan with --file."
            )
        _, engine = resolved
        # Ollama needs the model explicitly; the identity resolver is what
        # every other NICO entry point uses, so decomposition agrees with them.
        from openjarvis.nico.profile import describe_identity

        model = describe_identity(config).get("model", "") or ""
        if not model:
            raise click.ClickException(
                "No local model is configured, so the goal cannot be "
                "decomposed; set [nico] default_model or pass --file."
            )
        result = engine.generate([Message(role=Role.USER, content=prompt)], model=model)
        content = result.get("content", "") if isinstance(result, dict) else str(result)
        if not str(content).strip():
            raise click.ClickException("The local model returned an empty plan.")
        return str(content)

    return ask


def _plan_approver() -> Any:
    def approve(step: Any) -> bool:
        click.echo(f"Approval needed: {step.describe()}")
        for key, value in step.params.items():
            click.echo(f"  {key}: {value}")
        return bool(click.confirm("Run this step?", default=False))

    return approve


def _print_progress(run: Any, phase: str) -> None:
    click.echo(f"  {phase:>9} {run.id}", err=True)


@plan.command("run")
@click.argument("goal", nargs=-1)
@click.option(
    "--file",
    "plan_file",
    type=click.Path(exists=True, dir_okay=False),
    help="Run this JSON plan instead of decomposing a goal.",
)
@click.option("--json", "as_json", is_flag=True, help="Emit JSON instead of text.")
@click.option(
    "--dry-run", is_flag=True, help="Print the ordered plan without running it."
)
@click.option(
    "--yes", is_flag=True, help="Approve the plan's own checkpoints without asking."
)
@click.pass_context
def plan_run(
    ctx: click.Context,
    goal: tuple[str, ...],
    plan_file: str,
    as_json: bool,
    dry_run: bool,
    yes: bool,
) -> None:
    """Decompose GOAL with the local model, or run the plan in --file.

    Every step is dispatched through the permission gateway, so a tool that
    needs approval still asks even with ``--yes``; ``--yes`` only answers the
    planner's own checkpoints.
    """
    import json as json_module
    from pathlib import Path

    from openjarvis.nico.planner import NicoPlanError, Plan, TaskPlanner, decompose

    config = _active_config()
    executor = _plan_executor(config)
    available = tuple(sorted(spec.name for spec in executor.available_tools()))
    try:
        if plan_file:
            payload = json_module.loads(Path(plan_file).read_text(encoding="utf-8"))
            plan = Plan.from_dict(payload)
        else:
            text = " ".join(goal).strip()
            if not text:
                raise click.ClickException(
                    "Give a goal to decompose, or pass a plan with --file."
                )
            plan = decompose(
                text,
                _model_ask(config),
                available_tools=available,
                tool_docs=_describe_tools(executor),
            )
    except (NicoPlanError, ValueError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc

    # Refuse a plan this command cannot actually run, instead of discovering it
    # one failed step at a time.
    unknown = sorted({step.tool for step in plan.steps if step.tool} - set(available))
    if unknown:
        raise click.ClickException(
            "This install cannot run these tools: " + ", ".join(unknown)
        )
    agents = sorted({step.agent for step in plan.steps if step.agent})
    if agents:
        raise click.ClickException(
            "Agent steps run through the managed runtime; `nico plan` runs tool "
            "steps only: " + ", ".join(agents)
        )

    ordered = plan.order()
    if dry_run:
        if as_json:
            click.echo(
                json_module.dumps(
                    {
                        "goal": plan.goal,
                        "steps": [step.describe() for step in ordered],
                    },
                    indent=2,
                )
            )
        else:
            click.echo(f"Plan: {plan.goal}")
            for index, step in enumerate(ordered, 1):
                click.echo(f"  {index}. {step.describe()}")
        return

    planner = TaskPlanner(
        dispatch=_tool_dispatch(executor),
        approve=(lambda step: True) if yes else _plan_approver(),
        # Keep --json machine-readable: progress would interleave with it.
        on_progress=None if as_json else _print_progress,
    )
    try:
        report = planner.run(plan)
    except KeyboardInterrupt:  # pragma: no cover - interactive only
        planner.cancel("interrupted")
        raise click.ClickException(
            "Plan interrupted; the remaining steps were not run."
        ) from None

    if as_json:
        click.echo(json_module.dumps(report.to_dict(), indent=2))
    else:
        for run in report.steps:
            click.echo(f"[{run.status:>8}] {run.id}: {run.title}")
            if run.detail:
                click.echo(f"           {run.detail.splitlines()[0][:200]}")
        click.echo(report.summary())
    ctx.exit(0 if report.ok else 1)


__all__ = [
    "about",
    "health",
    "main",
    "permissions",
    "plan",
    "voice",
]
