"""Tests for NICO's task planner.

Most tests drive the plan engine with recorded dispatchers. The end-to-end
class uses the production wiring — the real ``ToolExecutor``, the real
permission gateway and the real ``calculator`` tool — so a plan is proven to run
through the same gates as any other NICO action.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from openjarvis.nico.planner import (
    MAX_STEPS,
    PLAN_BLOCKED,
    PLAN_CANCELLED,
    PLAN_COMPLETED,
    PLAN_FAILED,
    STEP_CANCELLED,
    STEP_DONE,
    STEP_FAILED,
    STEP_SKIPPED,
    NicoPlanError,
    Plan,
    TaskPlanner,
    decompose,
)


def plan_from(*steps: dict, goal: str = "test goal") -> Plan:
    return Plan.from_dict({"goal": goal, "steps": list(steps)})


def tool_step(identifier: str, tool: str = "think", **kwargs) -> dict:
    step = {"id": identifier, "title": identifier, "tool": tool, "params": {}}
    step.update(kwargs)
    return step


class Recorder:
    """A dispatcher that records calls and returns scripted results."""

    def __init__(self, results=None) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.results = results or {}

    def __call__(self, tool_name: str, params: dict):
        self.calls.append((tool_name, params))
        scripted = self.results.get(tool_name)
        if callable(scripted):
            return scripted(tool_name, params)
        if scripted is not None:
            return scripted
        return SimpleNamespace(success=True, content=f"{tool_name} ok")

    @property
    def names(self) -> list[str]:
        return [name for name, _ in self.calls]


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def test_a_step_needs_exactly_one_target():
    with pytest.raises(NicoPlanError, match="exactly one"):
        plan_from({"id": "one", "title": "both", "tool": "think", "agent": "worker"})
    with pytest.raises(NicoPlanError, match="exactly one"):
        plan_from({"id": "one", "title": "neither"})


def test_step_ids_must_be_unique_and_well_formed():
    with pytest.raises(NicoPlanError, match="at most"):
        plan_from(*[tool_step(f"s{index}") for index in range(MAX_STEPS + 1)])
    with pytest.raises(NicoPlanError, match="unique"):
        plan_from(tool_step("one"), tool_step("one"))
    with pytest.raises(NicoPlanError, match="letters, digits"):
        plan_from({"id": "bad id", "title": "x", "tool": "think"})


def test_a_plan_needs_a_goal_and_steps():
    with pytest.raises(NicoPlanError, match="goal"):
        Plan.from_dict({"steps": [tool_step("one")]})
    with pytest.raises(NicoPlanError, match="at least one step"):
        Plan.from_dict({"goal": "g", "steps": []})


def test_dependencies_must_exist_and_never_point_back():
    with pytest.raises(NicoPlanError, match="unknown step"):
        plan_from(tool_step("one", depends_on=["ghost"]))
    with pytest.raises(NicoPlanError, match="itself"):
        plan_from(tool_step("one", depends_on=["one"]))


def test_a_dependency_cycle_is_refused_before_anything_runs():
    with pytest.raises(NicoPlanError, match="cycle"):
        plan_from(
            tool_step("one", depends_on=["two"]),
            tool_step("two", depends_on=["one"]),
        )


def test_params_must_be_an_object():
    with pytest.raises(NicoPlanError, match="params"):
        plan_from(tool_step("one", params=["not", "a", "dict"]))


# ---------------------------------------------------------------------------
# Ordering
# ---------------------------------------------------------------------------


def test_order_follows_dependencies_not_declaration_order():
    plan = plan_from(
        tool_step("last", depends_on=["middle"]),
        tool_step("middle", depends_on=["first"]),
        tool_step("first"),
    )

    assert [step.id for step in plan.order()] == ["first", "middle", "last"]


def test_dependents_are_transitive():
    plan = plan_from(
        tool_step("one"),
        tool_step("two", depends_on=["one"]),
        tool_step("three", depends_on=["two"]),
    )

    assert plan.dependents("one") == ["two", "three"]
    assert plan.dependents("three") == []


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------


def test_a_plan_runs_its_steps_and_reports_completion():
    dispatch = Recorder()
    planner = TaskPlanner(dispatch=dispatch)

    report = planner.run(plan_from(tool_step("one"), tool_step("two")))

    assert report.status == PLAN_COMPLETED
    assert [run.status for run in report.steps] == [STEP_DONE, STEP_DONE]
    assert dispatch.names == ["think", "think"]
    assert report.to_dict()["status"] == PLAN_COMPLETED


def test_an_earlier_output_is_substituted_into_later_params():
    dispatch = Recorder(results={"first": SimpleNamespace(success=True, content="42")})
    plan = plan_from(
        tool_step("first", tool="first"),
        tool_step(
            "second",
            tool="second",
            params={"value": "${steps.first.output}", "note": "static"},
            depends_on=["first"],
        ),
    )

    planner = TaskPlanner(dispatch=dispatch)
    planner.run(plan)

    assert dispatch.calls[1] == ("second", {"value": "42", "note": "static"})


def test_params_may_reference_ids_that_contain_hyphens():
    dispatch = Recorder(
        results={"first": SimpleNamespace(success=True, content="144.0")}
    )
    plan = plan_from(
        tool_step("step-1", tool="first"),
        tool_step(
            "step-2",
            tool="second",
            params={"expression": "${steps.step-1.output}+1"},
            depends_on=["step-1"],
        ),
    )

    TaskPlanner(dispatch=dispatch).run(plan)

    assert dispatch.calls[1] == ("second", {"expression": "144.0+1"})


def test_an_unknown_output_reference_fails_the_step_instead_of_dispatching():
    dispatch = Recorder()
    plan = plan_from(
        tool_step("step-1", tool="first"),
        tool_step(
            "step-2",
            tool="second",
            params={"expression": "${steps.step1.output}+1"},
            depends_on=["step-1"],
        ),
    )

    report = TaskPlanner(dispatch=dispatch).run(plan)
    by_id = {run.id: run for run in report.steps}

    assert by_id["step-2"].status == STEP_FAILED
    assert "unknown step" in by_id["step-2"].detail
    assert "step1" in by_id["step-2"].detail
    assert dispatch.names == ["first"]


def test_a_failed_step_skips_its_dependents_and_fails_the_plan():
    dispatch = Recorder(
        results={"broken": SimpleNamespace(success=False, content="boom")}
    )
    plan = plan_from(
        tool_step("broken", tool="broken"),
        tool_step("after", depends_on=["broken"]),
        tool_step("unrelated"),
    )

    report = TaskPlanner(dispatch=dispatch).run(plan)
    by_id = {run.id: run for run in report.steps}

    assert report.status == PLAN_FAILED
    assert by_id["broken"].status == STEP_FAILED
    assert by_id["after"].status == STEP_SKIPPED
    assert "dependency" in by_id["after"].detail
    # An independent step still runs: failure is not a global abort.
    assert by_id["unrelated"].status == STEP_DONE
    assert "boom" in report.reason


def test_a_failing_dispatch_is_reported_not_raised():
    def explode(tool_name, params):
        raise RuntimeError("tool exploded")

    report = TaskPlanner(dispatch=explode).run(plan_from(tool_step("one")))

    assert report.status == PLAN_FAILED
    assert "tool exploded" in report.steps[0].detail


def test_retries_until_the_step_succeeds():
    attempts: list[int] = []

    def flaky(tool_name, params):
        attempts.append(1)
        ok = len(attempts) >= 3
        return SimpleNamespace(success=ok, content="done" if ok else "not yet")

    report = TaskPlanner(dispatch=flaky).run(plan_from(tool_step("one", max_retries=2)))

    assert report.status == PLAN_COMPLETED
    assert report.steps[0].attempts == 3
    assert report.steps[0].status == STEP_DONE


def test_retries_are_bounded():
    report = TaskPlanner(
        dispatch=lambda tool, params: SimpleNamespace(success=False, content="no")
    ).run(plan_from(tool_step("one", max_retries=1)))

    assert report.steps[0].attempts == 2
    assert report.steps[0].status == STEP_FAILED


# ---------------------------------------------------------------------------
# Approval checkpoints
# ---------------------------------------------------------------------------


def test_a_required_checkpoint_runs_only_when_approved():
    dispatch = Recorder()
    approved: list[str] = []

    def approve(step):
        approved.append(step.id)
        return True

    report = TaskPlanner(dispatch=dispatch, approve=approve).run(
        plan_from(tool_step("send", approval=True))
    )

    assert report.status == PLAN_COMPLETED
    assert approved == ["send"]
    assert dispatch.names == ["think"]


def test_a_declined_checkpoint_blocks_the_step_and_its_dependents():
    dispatch = Recorder()

    plan = plan_from(
        tool_step("send", approval=True),
        tool_step("confirm", depends_on=["send"]),
    )
    report = TaskPlanner(dispatch=dispatch, approve=lambda step: False).run(plan)
    by_id = {run.id: run for run in report.steps}

    assert report.status == PLAN_BLOCKED
    assert by_id["send"].status == STEP_SKIPPED
    assert "declined" in by_id["send"].detail
    assert by_id["confirm"].status == STEP_SKIPPED
    assert dispatch.calls == []


def test_a_checkpoint_with_no_approver_fails_closed():
    dispatch = Recorder()

    report = TaskPlanner(dispatch=dispatch).run(
        plan_from(tool_step("send", approval=True))
    )

    assert report.steps[0].status == STEP_SKIPPED
    assert "no approver" in report.steps[0].detail
    assert dispatch.calls == []


def test_an_approver_error_denies_the_step():
    def broken(step):
        raise RuntimeError("prompt crashed")

    report = TaskPlanner(dispatch=Recorder(), approve=broken).run(
        plan_from(tool_step("send", approval=True))
    )

    assert report.steps[0].status == STEP_SKIPPED
    assert "approval failed" in report.steps[0].detail


# ---------------------------------------------------------------------------
# Cancellation
# ---------------------------------------------------------------------------


def test_cancelling_before_the_run_executes_nothing():
    dispatch = Recorder()
    planner = TaskPlanner(dispatch=dispatch)
    planner.cancel("user stopped it")

    report = planner.run(plan_from(tool_step("one"), tool_step("two")))

    assert report.status == PLAN_CANCELLED
    assert [run.status for run in report.steps] == [STEP_CANCELLED, STEP_CANCELLED]
    assert report.reason == "user stopped it"
    assert dispatch.calls == []


def test_cancelling_mid_run_stops_the_remaining_steps():
    dispatch = Recorder()
    planner = TaskPlanner(dispatch=dispatch)

    def progress(run, phase):
        if run.id == "one" and phase == STEP_DONE:
            planner.cancel("enough")

    planner._on_progress = progress  # injected after construction for this test
    report = planner.run(plan_from(tool_step("one"), tool_step("two")))

    assert report.status == PLAN_CANCELLED
    assert report.steps[0].status == STEP_DONE
    assert report.steps[1].status == STEP_CANCELLED
    assert dispatch.names == ["think"]


def test_a_retry_stops_cancelling_further_attempts():
    calls: list[int] = []
    planner: TaskPlanner

    def failing(tool_name, params):
        calls.append(1)
        planner.cancel("stop retrying")
        return SimpleNamespace(success=False, content="again")

    planner = TaskPlanner(dispatch=failing, retry_delay=5.0, sleep=lambda s: None)
    report = planner.run(plan_from(tool_step("one", max_retries=5)))

    assert report.steps[0].status == STEP_CANCELLED
    assert len(calls) == 1
    assert report.status == PLAN_CANCELLED


# ---------------------------------------------------------------------------
# Agent steps
# ---------------------------------------------------------------------------


def test_an_agent_step_without_a_runner_fails_clearly():
    report = TaskPlanner(dispatch=Recorder()).run(
        plan_from({"id": "ask", "title": "ask the worker", "agent": "worker"})
    )

    assert report.steps[0].status == STEP_FAILED
    assert "no agent runner" in report.steps[0].detail


def test_an_agent_step_runs_through_the_runner():
    seen: list[tuple[str, str, dict]] = []

    def runner(agent, title, params):
        seen.append((agent, title, params))
        return "agent answer"

    report = TaskPlanner(dispatch=Recorder(), agent_runner=runner).run(
        plan_from(
            {"id": "ask", "title": "summarize", "agent": "worker", "params": {"n": 2}}
        )
    )

    assert report.steps[0].status == STEP_DONE
    assert report.steps[0].detail == "agent answer"
    assert seen == [("worker", "summarize", {"n": 2})]


# ---------------------------------------------------------------------------
# Decomposition
# ---------------------------------------------------------------------------


def test_decompose_validates_the_model_plan():
    reply = """```json
    {"goal": "water the plants", "steps": [
      {"id": "check", "title": "check soil", "tool": "think", "params": {"x": 1}},
      {"id": "act", "title": "water", "tool": "think", "depends_on": ["check"]}
    ]}
    ```"""

    plan = decompose(
        "water the plants", lambda prompt: reply, available_tools=["think"]
    )

    assert [step.id for step in plan.order()] == ["check", "act"]
    assert plan.steps[0].depends_on == ()


def test_decompose_strips_a_tool_signature_from_the_tool_name():
    reply = json.dumps(
        {
            "goal": "four squared",
            "steps": [
                {
                    "id": "calc",
                    "title": "multiply",
                    "tool": "calculator(expression)",
                    "params": {"expression": "4*4"},
                }
            ],
        }
    )

    plan = decompose(
        "four squared", lambda prompt: reply, available_tools=["calculator"]
    )

    assert plan.steps[0].tool == "calculator"


def test_decompose_accepts_dependencies_written_with_the_steps_prefix():
    reply = json.dumps(
        {
            "goal": "two steps",
            "steps": [
                {"id": "step-1", "title": "first", "tool": "think"},
                {
                    "id": "step-2",
                    "title": "second",
                    "tool": "think",
                    "depends_on": ["steps.step-1"],
                },
            ],
        }
    )

    plan = decompose("two steps", lambda prompt: reply, available_tools=["think"])

    assert plan.steps[1].depends_on == ("step-1",)
    assert [step.id for step in plan.order()] == ["step-1", "step-2"]


def test_decompose_repairs_a_bare_output_reference():
    reply = json.dumps(
        {
            "goal": "two steps",
            "steps": [
                {"id": "step-1", "title": "first", "tool": "calculator"},
                {
                    "id": "step-2",
                    "title": "second",
                    "tool": "calculator",
                    "params": {"expression": "step-1.output + 1"},
                    "depends_on": ["step-1"],
                },
            ],
        }
    )

    plan = decompose("two steps", lambda prompt: reply, available_tools=["calculator"])

    assert plan.steps[1].params["expression"] == "${steps.step-1.output} + 1"


def test_decompose_leaves_a_correct_reference_alone():
    correct = "${steps.step-1.output}+1"
    reply = json.dumps(
        {
            "goal": "two steps",
            "steps": [
                {"id": "step-1", "title": "first", "tool": "calculator"},
                {
                    "id": "step-2",
                    "title": "second",
                    "tool": "calculator",
                    "params": {"expression": correct},
                    "depends_on": ["step-1"],
                },
            ],
        }
    )

    plan = decompose("two steps", lambda prompt: reply, available_tools=["calculator"])

    assert plan.steps[1].params["expression"] == correct


def test_decompose_refuses_a_tool_that_is_not_available():
    reply = json.dumps(
        {
            "goal": "rm -rf",
            "steps": [{"id": "one", "title": "delete", "tool": "shell_exec"}],
        }
    )

    with pytest.raises(NicoPlanError, match="not available: shell_exec"):
        decompose("delete everything", lambda prompt: reply, available_tools=["think"])


def test_decompose_reports_non_json_and_empty_replies():
    with pytest.raises(NicoPlanError, match="empty plan"):
        decompose("g", lambda prompt: "   ")
    with pytest.raises(NicoPlanError, match="did not return a JSON plan"):
        decompose("g", lambda prompt: "I cannot help with that.")
    with pytest.raises(NicoPlanError, match="invalid JSON"):
        decompose("g", lambda prompt: '{"goal": "x", "steps": [')


def test_tool_docs_replace_the_bare_tool_list_in_the_prompt():
    prompts: list[str] = []

    def ask(prompt: str) -> str:
        prompts.append(prompt)
        return json.dumps(
            {"goal": "g", "steps": [{"id": "one", "title": "t", "tool": "think"}]}
        )

    decompose(
        "g",
        ask,
        available_tools=["think"],
        tool_docs="- think(thought)\n- calculator(expression)",
    )

    assert "- calculator(expression)" in prompts[0]
    assert "think(thought)" in prompts[0]


def test_the_prompt_names_the_tools_and_the_request():
    prompts: list[str] = []

    def ask(prompt: str) -> str:
        prompts.append(prompt)
        return json.dumps(
            {"goal": "g", "steps": [{"id": "one", "title": "t", "tool": "think"}]}
        )

    decompose("summarize the news", ask, available_tools=["think", "web_search"])

    assert "summarize the news" in prompts[0]
    assert "think, web_search" in prompts[0]
    assert "${steps.<id>.output}" in prompts[0]


# ---------------------------------------------------------------------------
# End to end: the real executor, gateway and tool
# ---------------------------------------------------------------------------


class TestEndToEnd:
    def test_a_two_step_plan_runs_through_the_real_gateway(
        self, isolated_openjarvis_home
    ):
        import openjarvis.nico.cli as cli_module
        from openjarvis.core.config import load_config

        config = load_config()
        executor = cli_module._plan_executor(config)
        dispatch = cli_module._tool_dispatch(executor)

        plan = plan_from(
            tool_step("calc", tool="calculator", params={"expression": "2+2"}),
            tool_step(
                "add",
                tool="calculator",
                params={"expression": "${steps.calc.output}+1"},
                depends_on=["calc"],
            ),
            goal="add one to two plus two",
        )

        report = TaskPlanner(dispatch=dispatch).run(plan)
        by_id = {run.id: run for run in report.steps}

        assert report.status == PLAN_COMPLETED, report.summary()
        assert by_id["calc"].status == STEP_DONE
        assert "4" in by_id["calc"].detail
        # The substitution carried the first result into the second call.
        assert "5" in by_id["add"].detail

    def test_a_plan_naming_an_unknown_tool_is_refused_not_dispatched(
        self, isolated_openjarvis_home
    ):
        import openjarvis.nico.cli as cli_module
        from openjarvis.core.config import load_config

        executor = cli_module._plan_executor(load_config())
        available = sorted(spec.name for spec in executor.available_tools())

        assert "shell_exec" not in available
        with pytest.raises(NicoPlanError, match="not available"):
            decompose(
                "run rm -rf /",
                lambda prompt: json.dumps(
                    {
                        "goal": "damage",
                        "steps": [{"id": "x", "title": "shell", "tool": "shell_exec"}],
                    }
                ),
                available_tools=available,
            )

    def test_the_cli_runs_a_plan_file_end_to_end(
        self, isolated_openjarvis_home, tmp_path
    ):
        import openjarvis.nico.cli as cli_module

        path = tmp_path / "plan.json"
        path.write_text(
            json.dumps(
                {
                    "goal": "sum",
                    "steps": [
                        {
                            "id": "calc",
                            "title": "two plus two",
                            "tool": "calculator",
                            "params": {"expression": "2+2"},
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )

        result = CliRunner().invoke(
            cli_module.plan, ["run", "--file", str(path), "--json"]
        )

        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["status"] == PLAN_COMPLETED
        assert payload["steps"][0]["id"] == "calc"

    def test_the_cli_dry_run_prints_the_ordered_plan(
        self, isolated_openjarvis_home, tmp_path
    ):
        import openjarvis.nico.cli as cli_module

        path = tmp_path / "plan.json"
        path.write_text(
            json.dumps(
                {
                    "goal": "ordered",
                    "steps": [
                        {"id": "b", "title": "second", "tool": "think"},
                        {
                            "id": "a",
                            "title": "first",
                            "tool": "think",
                            "depends_on": ["b"],
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )

        result = CliRunner().invoke(
            cli_module.plan, ["run", "--file", str(path), "--dry-run"]
        )

        assert result.exit_code == 0, result.output
        assert "Plan: ordered" in result.output
        assert result.output.index("b: second") < result.output.index("a: first")

    def test_the_cli_refuses_a_plan_with_an_unknown_tool(
        self, isolated_openjarvis_home, tmp_path
    ):
        import openjarvis.nico.cli as cli_module

        path = tmp_path / "plan.json"
        path.write_text('{"goal": "x", "steps": [{"id": "a", "tool": "b"}]}', "utf-8")

        result = CliRunner().invoke(cli_module.plan, ["run", "--file", str(path)])

        # A plan naming a tool this install does not have is refused up front,
        # not dispatched and reported as a mid-plan failure.
        assert result.exit_code == 1
        assert "cannot run these tools: b" in result.output
