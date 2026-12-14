"""Agent tools (app/engine/tools.py) and the agent's tool-calling loop."""

import asyncio
import json
from typing import Any

import pytest
from google.cloud import firestore

from app.engine import events
from app.engine.compiler import compile_flow
from app.engine.context import NodeContext, RunContext
from app.engine.executor import NodeError, NodeResult
from app.engine.runner import Runner
from app.engine.tools import AgentTool, ToolKind, agent_tools, call_tool, input_parameters
from app.repositories.runs import (
    CALL_ARGUMENTS_MAX_CHARS,
    CALL_OUTPUT_MAX_CHARS,
    MAX_RECORDED_CALLS,
    RUN_CALLS_BUDGET,
    RunRecorder,
)
from tests.flows import edge, flow, node, tool_edge


def plan_with_tools(*tools: dict[str, Any], **agent_data: Any):
    agent = node("a", "agent_node", "lead", model="mock/tools", **agent_data)
    return compile_flow(
        flow(
            [node("t", "trigger_manual", "trigger", input="cats"), agent, *tools],
            [edge("t", "a"), *(tool_edge("a", t["id"]) for t in tools)],
        )
    )


def run_plan(plan, input: str | None = None) -> tuple[Any, list[dict]]:
    collected: list[dict] = []
    outcome = asyncio.run(Runner(plan, run_id="r", input=input, sink=collected.append).run())
    return outcome, collected


class TestParameters:
    def test_named_inputs_become_string_parameters(self) -> None:
        plan = plan_with_tools(
            node(
                "api",
                "tool_http",
                "orders",
                url="https://x.io/orders/{{input.order_id}}?q={{ input.query.0 }}",
                body='{"id": "{{input.order_id}}"}',
            )
        )
        schema, bare = input_parameters(plan.node("api"))
        assert bare is False
        assert schema == {
            "type": "object",
            "properties": {
                "order_id": {"type": "string", "description": "Value for {{input.order_id}}"},
                "query": {"type": "string", "description": "Value for {{input.query}}"},
            },
            "required": ["order_id", "query"],
            "additionalProperties": False,
        }

    def test_a_bare_input_is_one_input_parameter(self) -> None:
        plan = plan_with_tools(node("w", "agent_node", "writer", model="mock/echo"))
        schema, bare = input_parameters(plan.node("w"))  # Task defaults to {{input}}
        assert bare is True and list(schema["properties"]) == ["input"]

    def test_no_references_no_parameters(self) -> None:
        plan = plan_with_tools(node("api", "tool_http", url="https://x.io/status"))
        assert input_parameters(plan.node("api")) == (
            {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
            False,
        )


def test_agent_tools_describe_each_attached_node() -> None:
    plan = plan_with_tools(
        node("w", "agent_node", "writer", label="Writer", model="mock/echo"),
        node("w2", "agent_node", "editor", model="mock/echo", tool_description="  Fixes typos. "),
    )
    tools = agent_tools(plan, "a")
    assert [t.name for t in tools] == ["writer", "editor"]
    assert tools[0].description.startswith("Ask the “Writer” agent")
    assert tools[1].description == "Fixes typos."
    assert tools[0].schema()["function"]["name"] == "writer"
    assert tools[0].input_from({"input": "draft"}) == "draft"


def _ctx(events_out: list[dict]) -> NodeContext:
    plan = plan_with_tools(node("w", "agent_node", "writer", model="mock/echo"))
    return RunContext(plan, run_id="r", input=None, sink=events_out.append).node("a")


def _tool(run, parameters=None) -> dict[str, AgentTool]:
    plan = plan_with_tools(node("w", "agent_node", "writer", model="mock/echo"))
    schema = parameters or {"type": "object", "properties": {}}
    return {"x": AgentTool("x", plan.node("w"), "d", schema, False, ToolKind(run))}


class TestCallTool:
    def call(self, run, arguments: str = "{}", name: str = "x") -> tuple[str, list[dict]]:
        out: list[dict] = []
        text = asyncio.run(call_tool(_ctx(out), _tool(run), "c1", name, arguments))
        return text, out

    def test_success(self) -> None:
        async def run(ctx: NodeContext) -> NodeResult:
            return NodeResult({"echo": ctx.input})

        text, out = self.call(run, '{"q": "hi"}')
        assert json.loads(text) == {"echo": {"q": "hi"}}
        assert [e["type"] for e in out] == ["tool_call", "tool_result"]
        assert out[0] | {"at": None} == {
            "type": "tool_call",
            "node_id": "a",
            "tool_node_id": "w",
            "call_id": "c1",
            "name": "x",
            "arguments": {"q": "hi"},
            "at": None,
        }
        assert out[1]["status"] == "succeeded" and out[1]["output"] == {"echo": {"q": "hi"}}

    @pytest.mark.parametrize(
        ("run", "arguments", "name", "error"),
        [
            ("node_error", "{}", "x", "the API said no"),
            ("crash", "{}", "x", "Unexpected error: RuntimeError: boom"),
            ("ok", "{not json", "x", "Invalid arguments"),
            ("ok", "[1]", "x", "Invalid arguments (arguments must be a JSON object)"),
            ("ok", "{}", "nope", "There is no tool called “nope”"),
        ],
    )
    def test_failures_go_back_to_the_model(self, run, arguments, name, error) -> None:
        async def node_error(ctx: NodeContext) -> NodeResult:
            raise NodeError("the API said no")

        async def crash(ctx: NodeContext) -> NodeResult:
            raise RuntimeError("boom")

        async def ok(ctx: NodeContext) -> NodeResult:
            return NodeResult("fine")

        fn = {"node_error": node_error, "crash": crash, "ok": ok}[run]
        text, out = self.call(fn, arguments, name)
        assert json.loads(text)["error"].startswith(error)
        assert out[-1]["type"] == "tool_result" and out[-1]["status"] == "failed"
        assert out[-1]["error"].startswith(error) and "output" not in out[-1]

    def test_a_call_without_a_needed_argument_is_sent_back_with_what_is_expected(self) -> None:
        ran: list[Any] = []

        async def search(ctx: NodeContext) -> NodeResult:
            ran.append(ctx.input)
            return NodeResult("")

        def call(arguments: str, *required: str) -> tuple[str, list[dict]]:
            out: list[dict] = []
            schema = {
                "type": "object",
                "properties": {name: {"type": "string"} for name in ("query", "site")},
                "required": list(required),
            }
            tools = _tool(search, schema)
            return asyncio.run(call_tool(_ctx(out), tools, "c1", "x", arguments)), out

        # A model's guess at the name (seen with a real model, five times in a row).
        text, out = call('{"queries": ["cats", "dogs"]}', "query")
        assert json.loads(text) == {
            "error": "Missing argument: query. This tool doesn't take: queries. "
            "Its arguments are: query, site."
        }
        assert out[-1]["status"] == "failed" and ran == []
        text, _ = call("{}", "query", "site")
        assert json.loads(text)["error"] == (
            "Missing arguments: query, site. Its arguments are: query, site."
        )

        # Everything needed is there: extras are ignored, optional ones can be left out.
        text, out = call('{"query": "cats", "limit": 3}', "query")
        assert out[-1]["status"] == "succeeded" and ran == [{"query": "cats", "limit": 3}]
        # An empty result is said in words; the event keeps what the tool returned.
        assert text == "(empty result)" and out[-1]["output"] == ""

    def test_timeout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.core.config import Settings

        monkeypatch.setattr(
            "app.engine.tools.get_settings", lambda: Settings(tool_timeout_seconds=1)
        )

        async def slow(ctx: NodeContext) -> NodeResult:
            await asyncio.sleep(5)
            return NodeResult()

        text, _ = self.call(slow)
        assert json.loads(text) == {"error": "The tool didn't finish within 1 s"}

    def test_agents_used_as_tools_get_their_own_timeout(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.core.config import Settings

        settings = Settings(tool_timeout_seconds=60, agent_tool_timeout_seconds=1)
        monkeypatch.setattr("app.engine.tools.get_settings", lambda: settings)

        async def slow(ctx: NodeContext) -> NodeResult:
            await asyncio.sleep(5)
            return NodeResult()

        out: list[dict] = []
        tools = _tool(slow)
        tools["x"] = AgentTool("x", tools["x"].node, "d", {}, False, ToolKind(slow, agent=True))
        text = asyncio.run(call_tool(_ctx(out), tools, "c1", "x", "{}"))
        assert json.loads(text) == {"error": "The tool didn't finish within 1 s"}

    def test_what_a_tool_does_is_reported_inside_its_call(self) -> None:
        async def inner(ctx: NodeContext) -> NodeResult:
            ctx.token("deep")
            return NodeResult("ok")

        async def worker(ctx: NodeContext) -> NodeResult:
            ctx.token("thinking")
            ctx.log("note")
            # The tool is an agent with a tool of its own.
            await call_tool(ctx, _tool(inner), "c2", "x", "{}")
            return NodeResult("done")

        _, out = self.call(worker)
        seen = [(e["type"], e.get("call_id"), e.get("parent_call_id")) for e in out]
        assert seen == [
            ("tool_call", "c1", None),  # made by a step: the top of the tree
            ("token", "c1", None),
            ("log", "c1", None),
            ("tool_call", "c2", "c1"),
            ("token", "c2", None),
            ("tool_result", "c2", None),
            ("tool_result", "c1", None),
        ]

    def test_long_results_are_cut(self) -> None:
        async def big(ctx: NodeContext) -> NodeResult:
            return NodeResult("x" * 250_000)

        text, out = self.call(big)
        assert len(text) < 200_100 and text.endswith("[… cut after 200000 characters]")
        assert out[-1]["output"] == "x" * 250_000  # the event keeps the full output


def test_agent_calls_an_agent_tool_and_answers_with_the_results() -> None:
    plan = plan_with_tools(
        node("w", "agent_node", "writer", model="mock/echo", prompt="Write about {{input}}")
    )
    outcome, out = run_plan(plan)
    assert outcome.status == "succeeded"
    assert outcome.outputs["a"] == "Tool results: writer: Write about cats"
    kinds = [(e["type"], e.get("node_id"), e.get("tool_node_id")) for e in out]
    assert ("tool_call", "a", "w") in kinds and ("tool_result", "a", "w") in kinds
    # The worker streamed its own reply under its own node id, as part of the call.
    [call] = [e for e in out if e["type"] == "tool_call"]
    worker_tokens = [e for e in out if e["type"] == "token" and e["node_id"] == "w"]
    assert "".join(e["text"] for e in worker_tokens) == "Write about cats"
    assert {e["call_id"] for e in worker_tokens} == {call["call_id"]}
    # The step's own text belongs to no call.
    assert not any("call_id" in e for e in out if e["type"] == "token" and e["node_id"] == "a")
    # Tools aren't steps: no node_started / node_finished for the worker.
    assert not any(e.get("node_id") == "w" and e["type"].startswith("node_") for e in out)


def test_tool_rounds_are_capped_then_the_agent_must_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.llm import ChatResult, ToolCall

    rounds: list[str | None] = []

    async def always_calls(model, messages, *, tools, tool_choice, on_text, **kw):
        if tools is None:  # the worker agent (no tools of its own)
            return ChatResult("worked")
        rounds.append(tool_choice)
        if tool_choice == "none":
            return ChatResult("final answer")
        return ChatResult(tool_calls=[ToolCall(f"c{len(rounds)}", "writer", '{"input": "x"}')])

    monkeypatch.setattr("app.nodes.executors.agent.complete", always_calls)
    plan = plan_with_tools(node("w", "agent_node", "writer", model="mock/echo"), max_tool_steps=2)
    outcome, out = run_plan(plan)
    assert rounds == [None, None, "none"]
    assert outcome.outputs["a"] == "final answer"
    assert sum(e["type"] == "tool_call" for e in out) == 2


def test_running_out_of_tool_rounds_without_an_answer_is_pointed_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.llm import ChatResult, ToolCall

    async def never_answers(model, messages, *, tools, tool_choice, on_text, **kw):
        if tools is None:
            return ChatResult("worked")
        if tool_choice == "none":
            return ChatResult("")  # seen with a real model after five failed calls
        return ChatResult(tool_calls=[ToolCall("c", "writer", '{"input": "x"}')])

    monkeypatch.setattr("app.nodes.executors.agent.complete", never_answers)
    plan = plan_with_tools(node("w", "agent_node", "writer", model="mock/echo"), max_tool_steps=2)
    outcome, out = run_plan(plan)
    assert outcome.status == "succeeded" and outcome.outputs["a"] == ""
    [warning] = [e for e in out if e["type"] == "log" and e["level"] == "warning"]
    assert warning["node_id"] == "a"
    assert warning["message"].startswith("The model used all 2 rounds of tool calls and then gave")


def test_calls_get_ids_that_are_unique_in_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """Models number their calls from 0 in every reply; the run's events must not."""
    from app.llm import ChatResult, ToolCall

    seen_by_model: list[list[str]] = []

    async def same_id_every_round(model, messages, *, tools, tool_choice, on_text, **kw):
        if tools is None:
            return ChatResult("worked")
        seen_by_model.append([m["tool_call_id"] for m in messages if m["role"] == "tool"])
        if len(seen_by_model) == 3:
            return ChatResult("final answer")
        return ChatResult(tool_calls=[ToolCall("call_0", "writer", '{"input": "x"}')])

    monkeypatch.setattr("app.nodes.executors.agent.complete", same_id_every_round)
    _, out = run_plan(plan_with_tools(node("w", "agent_node", "writer", model="mock/echo")))
    ids = [e["call_id"] for e in out if e["type"] == "tool_call"]
    assert len(set(ids)) == 2 and "call_0" not in ids
    assert [e["call_id"] for e in out if e["type"] == "tool_result"] == ids
    # The model still gets its own ids back with the results.
    assert seen_by_model == [[], ["call_0"], ["call_0", "call_0"]]


def _record(event_list: list[dict]) -> dict:
    writes: list[dict] = []

    class Repo:
        async def update(self, run_id: str, fields: dict) -> None:
            writes.append(fields)

    async def main() -> None:
        recorder = RunRecorder(Repo(), "r")  # type: ignore[arg-type]
        for e in event_list:
            recorder.record(e)
        await recorder.close()

    asyncio.run(main())
    merged: dict = {}
    for w in writes:
        merged |= w
    return merged


def test_recorder_keeps_each_tools_latest_call() -> None:
    merged = _record(
        [
            events.tool_call("a", "w", "c1", "writer", {"input": "x"}),
            events.tool_result("a", "w", "c1", error="no"),
            events.tool_call("a", "w", "c2", "writer", {"input": "y"}),
            events.tool_result("a", "w", "c2", output="done"),
            events.tool_call("a", "", "c3", "ghost", {}),  # unknown tool: no node to update
        ]
    )
    state = merged["node_states.w"]
    assert state["status"] == "succeeded" and state["calls"] == 2
    assert json.loads(state["output_json"]) == "done" and "error" not in state
    assert "node_states." not in merged


class TestRecordedCalls:
    def test_every_call_is_kept_with_its_place_in_the_tree(self) -> None:
        merged = _record(
            [
                events.tool_call("lead", "w", "c1", "writer", {"input": "x"}),
                events.tool_call("w", "s", "c2", "search", {"query": "q"}, parent_call_id="c1"),
                events.tool_result("w", "s", "c2", output=[{"title": "T"}]),
                events.tool_result("lead", "w", "c1", output="done"),
                events.tool_call("lead", "", "c3", "ghost", "{oops"),
                events.tool_result("lead", "", "c3", error="There is no tool called “ghost”"),
            ]
        )
        calls = {k.removeprefix("tool_calls."): v for k, v in merged.items() if "tool_calls." in k}
        assert list(calls) == ["c1", "c2", "c3"]
        assert [c["seq"] for c in calls.values()] == [1, 2, 3]
        outer, inner, ghost = calls.values()
        assert outer["node_id"] == "lead" and outer["tool_node_id"] == "w"
        assert outer["status"] == "succeeded" and json.loads(outer["output_json"]) == "done"
        assert json.loads(outer["arguments_json"]) == {"input": "x"}
        assert "parent_call_id" not in outer and outer["started_at"] <= outer["finished_at"]
        assert inner["node_id"] == "w" and inner["parent_call_id"] == "c1"
        assert json.loads(inner["output_json"]) == [{"title": "T"}]
        assert ghost["tool_node_id"] == "" and ghost["status"] == "failed"
        assert ghost["error"] == "There is no tool called “ghost”" and "output_json" not in ghost
        assert json.loads(ghost["arguments_json"]) == "{oops"

    def test_long_arguments_and_results_are_cut(self) -> None:
        merged = _record(
            [
                events.tool_call("a", "w", "c1", "writer", {"input": "x" * 5_000}),
                events.tool_result("a", "w", "c1", output="y" * 50_000),
            ]
        )
        call = merged["tool_calls.c1"]
        assert call["arguments_truncated"] is True
        assert len(call["arguments_json"]) == CALL_ARGUMENTS_MAX_CHARS
        assert call["output_truncated"] is True
        assert call["output_json"] == "y" * CALL_OUTPUT_MAX_CHARS
        # The tool node itself keeps as much as any step's output.
        assert merged["node_states.w"]["output_truncated"] is True
        assert len(merged["node_states.w"]["output_json"]) == 20_000

    def test_calls_share_a_budget(self) -> None:
        batch = []
        for i in range(40):
            batch.append(events.tool_call("a", "w", f"c{i}", "writer", {}))
            batch.append(events.tool_result("a", "w", f"c{i}", output="y" * 50_000))
        merged = _record(batch)
        kept = sum(
            len(v["output_json"]) + len(v["arguments_json"])
            for k, v in merged.items()
            if k.startswith("tool_calls.")
        )
        assert kept == RUN_CALLS_BUDGET
        assert merged["tool_calls.c39"]["output_json"] == ""
        assert merged["tool_calls.c39"]["output_truncated"] is True

    def test_only_the_first_calls_are_kept(self) -> None:
        batch = []
        for i in range(MAX_RECORDED_CALLS + 2):
            batch.append(events.tool_call("a", "w", f"c{i}", "writer", {}))
            batch.append(events.tool_result("a", "w", f"c{i}", output="ok"))
        merged = _record(batch)
        assert sum(k.startswith("tool_calls.") for k in merged) == MAX_RECORDED_CALLS
        assert merged["tool_calls_truncated"] is True
        assert f"tool_calls.c{MAX_RECORDED_CALLS}" not in merged
        assert merged["node_states.w"]["calls"] == MAX_RECORDED_CALLS + 2  # still counted

    def test_calls_inside_a_call_that_was_not_kept_are_not_kept_either(self) -> None:
        batch = [
            events.tool_call("a", "w", f"c{i}", "writer", {}) for i in range(MAX_RECORDED_CALLS)
        ]
        batch.append(events.tool_call("a", "w", "late", "writer", {}))
        batch.append(events.tool_call("w", "s", "inside", "search", {}, parent_call_id="late"))
        assert not {"tool_calls.late", "tool_calls.inside"} & set(_record(batch))

    def test_a_step_that_runs_again_keeps_its_latest_calls(self) -> None:
        """Loops: like a node's entry, its calls describe the latest pass — and the earlier
        ones make room, so a long loop doesn't end with only its first passes on record."""
        first_pass = [
            events.node_started("lead", 1),
            events.tool_call("lead", "w", "old", "writer", {"input": "x" * 5_000}),
            events.tool_call("w", "s", "old_inner", "search", {}, parent_call_id="old"),
            events.tool_result("w", "s", "old_inner", output="y" * 50_000),
            events.tool_result("lead", "w", "old", output="z" * 50_000),
            events.node_started("other"),
            events.tool_call("other", "w", "theirs", "writer", {}),
        ]
        merged = _record(
            [
                *first_pass,
                events.node_started("lead", 2),
                events.tool_call("lead", "w", "new", "writer", {}),
            ]
        )
        calls = {k.removeprefix("tool_calls."): v for k, v in merged.items() if "tool_calls." in k}
        assert calls["old"] is firestore.DELETE_FIELD
        assert calls["old_inner"] is firestore.DELETE_FIELD
        assert calls["theirs"]["status"] == "running" and calls["new"]["seq"] == 4

        # Their share of the budget is free again: 40 more full-size results fit exactly as
        # they do in a fresh run (see test_calls_share_a_budget).
        refill = [events.node_started("lead", 2)]
        for i in range(25):
            refill.append(events.tool_call("lead", "w", f"c{i}", "writer", {}))
            refill.append(events.tool_result("lead", "w", f"c{i}", output="y" * 50_000))
        merged = _record([*first_pass[:5], *refill])
        assert merged["tool_calls.c23"]["output_truncated"] is True
        assert len(merged["tool_calls.c23"]["output_json"]) == CALL_OUTPUT_MAX_CHARS
        assert (
            len(merged["tool_calls.c24"]["output_json"])
            == RUN_CALLS_BUDGET - 24 * (CALL_OUTPUT_MAX_CHARS + 2) - 2
        )

    def test_calls_still_running_when_the_run_ends_are_cancelled(self) -> None:
        merged = _record(
            [
                events.node_started("a"),
                events.tool_call("a", "w", "c1", "writer", {}),
                events.tool_result("a", "w", "c1", output="ok"),
                events.tool_call("a", "s", "c2", "search", {}),
                events.node_finished("a", "cancelled"),
                events.run_finished("cancelled"),
            ]
        )
        assert merged["tool_calls.c1"]["status"] == "succeeded"
        assert merged["tool_calls.c2"]["status"] == "cancelled"
        assert merged["tool_calls.c2"]["finished_at"] == merged["finished_at"]
        assert merged["node_states.s"]["status"] == "cancelled"
        assert merged["node_states.w"]["status"] == "succeeded"
