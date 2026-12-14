"""The template gallery (frontend/src/templates/*.mesh.json): every template is a flow this
backend accepts, finds no fault with and can run — with the mock models, so nothing leaves the
machine. The frontend checks the same files against the editor (src/templates/index.test.ts)."""

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from app.engine.compiler import compile_flow
from app.engine.runner import Runner
from app.engine.tools import agent_tools
from app.engine.validation import validate_flow, with_defaults
from app.schemas.flow import Flow
from app.schemas.node_types import NodeType

TEMPLATES_DIR = Path(__file__).resolve().parents[2] / "frontend" / "src" / "templates"
FILES = sorted(TEMPLATES_DIR.glob("*.mesh.json"))

pytestmark = pytest.mark.skipif(not TEMPLATES_DIR.exists(), reason="frontend not checked out")

AGENTS = (NodeType.AGENT_NODE.value, NodeType.AGENT_SUPERVISOR.value)
#: What a template still needs from its user when it's opened (same list as the frontend test).
EXPECTED_ISSUES = {"answer-from-documents": ["required:node_retriever:knowledge_base_id"]}


def load(path: Path, *, configured: bool = False) -> Flow:
    """The template as the gallery creates it, with the mock models: supervisors hand every
    task to every worker (`mock/tools`), other agents repeat their prompt (`mock/echo`) — so no
    tool reaches for the network. `configured`: with what the user is asked to choose."""
    raw = json.loads(path.read_text("utf-8"))
    for node in raw["nodes"]:
        if node["type"] in AGENTS:
            assert "model" not in node["data"], f"{node['id']}: templates leave the model out"
            supervisor = node["type"] == NodeType.AGENT_SUPERVISOR.value
            node["data"]["model"] = "mock/tools" if supervisor else "mock/echo"
        if configured and node["type"] == NodeType.KB_RETRIEVER.value:
            node["data"]["knowledge_base_id"] = "kb1"
    return with_defaults(Flow.model_validate({**raw, "flow_id": "f1"}))


@pytest.fixture(autouse=True)
def instant_mock_models(monkeypatch: pytest.MonkeyPatch) -> None:
    """The mock models type a word every 30 ms; these prompts are long."""
    monkeypatch.setattr("app.llm.MOCK_WORD_DELAY_SECONDS", 0)


class FakeTables:
    def __init__(self) -> None:
        self.writes: list[dict[str, Any]] = []

    async def write_row(self, table: str, row: dict[str, Any], **kw: Any) -> dict[str, Any]:
        self.writes.append({"table": table, "row": row})
        return {"table": table, "table_id": "t1", "row_id": "r1", "created": True, "row": row}


class FakeKnowledge:
    async def search(self, knowledge_base_id: str, query: str, top_k: int) -> list[dict[str, Any]]:
        return [{"text": f"About: {query}", "source": "faq.md", "page": None, "score": 0.9}]


def run(path: Path) -> tuple[Any, list[dict], FakeTables]:
    events: list[dict] = []
    tables = FakeTables()
    runner = Runner(
        compile_flow(load(path, configured=True)),
        run_id="r",
        input=None,  # each trigger's own default: its input, Test body or the current time
        sink=events.append,
        tables=tables,
        knowledge=FakeKnowledge(),  # type: ignore[arg-type]
    )
    return asyncio.run(runner.run()), events, tables


def output_of(events: list[dict], node_id: str) -> Any:
    return next(
        e["output"] for e in events if e["type"] == "node_finished" and e["node_id"] == node_id
    )


def test_there_are_templates() -> None:
    assert len(FILES) >= 6


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.name.removesuffix(".mesh.json"))
class TestEveryTemplate:
    def test_has_nothing_to_fix_when_opened(self, path: Path) -> None:
        issues = validate_flow(load(path))
        name = path.name.removesuffix(".mesh.json")
        assert [i.id for i in issues] == EXPECTED_ISSUES.get(name, [])

    def test_offers_its_tools_under_readable_names(self, path: Path) -> None:
        flow = load(path, configured=True)
        plan = compile_flow(flow)
        for node in flow.nodes:
            if node.type.value in AGENTS:
                names = [tool.name for tool in agent_tools(plan, node.id)]
                assert len(set(names)) == len(names)
                assert not [n for n in names if n.startswith("node_")]

    def test_runs_and_every_reference_finds_its_value(self, path: Path) -> None:
        outcome, events, _ = run(path)
        # The approval template stops at its gate; everything else runs to the end.
        expected = "paused" if path.name.startswith("human-approval") else "succeeded"
        assert outcome.status == expected, [e for e in events if e["type"] == "run_finished"]
        problems = [e for e in events if e["type"] == "log" and e["level"] != "info"]
        assert problems == []
        assert not [e for e in events if e["type"] == "tool_result" and e["status"] == "failed"]

    def test_starts_safe(self, path: Path) -> None:
        for node in load(path).nodes:
            if "test_mode" in node.data:
                assert node.data["test_mode"] is True
            if node.type == NodeType.TRIGGER_CRON:
                assert node.data["enabled"] is False
            assert not node.data.get("credential_id")
            assert not node.data.get("secret")


def template(name: str) -> Path:
    return TEMPLATES_DIR / f"{name}.mesh.json"


def test_the_content_team_is_asked_and_answers() -> None:
    outcome, events, _ = run(template("content-team"))
    calls = [(e["node_id"], e["tool_node_id"]) for e in events if e["type"] == "tool_call"]
    assert sorted(calls) == [
        ("node_lead", "node_researcher"),
        ("node_lead", "node_reviewer"),
        ("node_lead", "node_writer"),
    ]
    assert "small teams should write down their decisions" in output_of(events, "node_result")


def test_the_loop_ends_when_the_critic_approves() -> None:
    # mock/echo never approves: the loop runs out of rounds and still delivers the last draft.
    outcome, events, _ = run(template("write-critique-improve"))
    passes = [e["iteration"] for e in events if e["type"] == "node_started" and e.get("iteration")]
    assert max(passes) == 3
    assert "water bottle" in output_of(events, "node_result")
    # What's shown is the writer's last draft, not the critic's verdict that ended the loop
    # (with a real model that verdict is the word APPROVED).
    drafts = [
        e["output"]
        for e in events
        if e["type"] == "node_finished" and e["node_id"] == "node_writer"
    ]
    assert output_of(events, "node_result") == drafts[-1]
    assert output_of(events, "node_result") != output_of(events, "node_loop")


def test_triage_routes_by_the_classifiers_word(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.llm import ChatResult

    verdict = "NORMAL"

    async def classify(model, messages, **kw):
        return ChatResult(verdict)

    monkeypatch.setattr("app.nodes.executors.agent.complete", classify)
    _, events, tables = run(template("triage-and-route"))
    [write] = tables.writes
    assert write["table"] == "Support backlog" and write["row"]["priority"] == "normal"
    assert "checkout page" in write["row"]["request"]
    skipped = {e["node_id"] for e in events if e.get("status") == "skipped"}
    assert skipped == {"node_slack"}

    verdict = " urgent\n"  # compared without case or surrounding space
    _, events, tables = run(template("triage-and-route"))
    assert tables.writes == []
    alert = output_of(events, "node_slack")
    assert alert["sent"] is False and alert["channel"] == "#support-urgent"  # Test mode
    assert alert["text"].startswith("Urgent request:\nOur checkout page")


def test_the_reply_endpoint_answers_and_logs() -> None:
    _, events, tables = run(template("ai-reply-endpoint"))
    response = output_of(events, "node_response")
    assert response["status_code"] == 200
    assert response["headers"]["Content-Type"].startswith("application/json")
    reply = json.loads(response["body"])["reply"]
    assert "Customer name: Ada" in reply and "arrived damaged" in reply
    [write] = tables.writes
    assert write == {
        "table": "Support messages",
        "row": {
            "name": "Ada",
            "message": "My order arrived damaged. What can I do?",
            "reply": reply,
        },
    }


def test_answers_come_from_the_passages_found() -> None:
    _, events, _ = run(template("answer-from-documents"))
    answer = output_of(events, "node_answer")
    assert "Question:\nHow do I reset my password?" in answer
    assert "About: How do I reset my password?" in answer and "faq.md" in answer


def test_the_briefing_knows_its_date_and_is_not_sent() -> None:
    _, events, _ = run(template("daily-briefing"))
    email = output_of(events, "node_email")
    assert email["sent"] is False and email["to"] == ["you@example.com"]
    assert "Date: 20" in email["body"]  # the time the schedule fired (here: now)
