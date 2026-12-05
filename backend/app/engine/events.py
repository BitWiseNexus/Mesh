"""Run events: what the runner reports while a flow executes.

They are streamed to the editor over SSE (`GET /runs/{id}/stream`) and drive persistence: only
status transitions and outputs reach Firestore; tokens and logs are stream-only (context.md D2).

    run_started    {run_id, trigger_id}
    node_started   {node_id, iteration?}                 iteration: inside a loop (1, 2, …)
    token          {node_id, text, call_id?}             streamed LLM output
    log            {node_id?, level, message, call_id?}
    tool_call      {node_id, tool_node_id, call_id, name, arguments, parent_call_id?}
                   an agent (node_id) calls the node attached as its tool
    tool_result    {node_id, tool_node_id, call_id, status, output?, error?}
                   status: succeeded | failed (the error goes back to the agent)
    node_finished  {node_id, status, output?, handles?, error?}
                   status: succeeded | failed | skipped | cancelled
                   handles: the output handles that delivered (others were skipped)
    run_finished   {status, error?}                      status: succeeded | failed | cancelled
    approval_requested {node_id, message, content, allow_edit}   an Approval Gate waits
    approval_decided   {node_id, approved, edited}               a reviewer answered (resume)
    run_paused     {pending}                             nothing else can run until someone
                                                         answers the pending approvals (node ids)
    run_resumed    {}                                    a paused run continues

Tool calls nest (a supervisor calls a worker agent, which calls its own tools), so they form a
tree: `call_id` is unique within the run; a `tool_call` made by an agent that is itself running as
a tool carries that call's id as `parent_call_id`, and so do — as `call_id` — the `token` and `log`
events of whatever runs inside a call. Events of ordinary steps have neither.

Every event also has `type` and `at` (ISO-8601 UTC); the event log adds `seq` (1, 2, …).
"""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Literal

RunEvent = dict[str, Any]
#: Receives events synchronously, in order. Must not block (no I/O): buffer and write elsewhere.
EventSink = Callable[[RunEvent], None]

NodeStatus = Literal["pending", "running", "waiting", "succeeded", "failed", "skipped", "cancelled"]
RunStatus = Literal["queued", "running", "paused", "succeeded", "failed", "cancelled"]
LogLevel = Literal["info", "warning", "error"]

FINISHED_RUN_STATUSES: frozenset[str] = frozenset({"succeeded", "failed", "cancelled"})
#: Not executing anywhere: finished, or paused (its state is saved and nothing runs until resumed).
SETTLED_RUN_STATUSES: frozenset[str] = FINISHED_RUN_STATUSES | {"paused"}


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


def event(type: str, **fields: Any) -> RunEvent:
    return {"type": type, **{k: v for k, v in fields.items() if v is not None}, "at": now_iso()}


def run_started(run_id: str, trigger_id: str) -> RunEvent:
    return event("run_started", run_id=run_id, trigger_id=trigger_id)


def node_started(node_id: str, iteration: int | None = None) -> RunEvent:
    """`iteration`: for steps inside a loop, which pass of the innermost loop this is (1, 2, …)."""
    return event("node_started", node_id=node_id, iteration=iteration)


def token(node_id: str, text: str, call_id: str | None = None) -> RunEvent:
    """`call_id`: the tool call this text was produced in (an agent running as a tool)."""
    return event("token", node_id=node_id, call_id=call_id, text=text)


def log(
    message: str,
    level: LogLevel = "info",
    node_id: str | None = None,
    call_id: str | None = None,
) -> RunEvent:
    return event("log", node_id=node_id, call_id=call_id, level=level, message=message)


def tool_call(
    node_id: str,
    tool_node_id: str,
    call_id: str,
    name: str,
    arguments: Any,
    parent_call_id: str | None = None,
) -> RunEvent:
    """`parent_call_id`: the call the calling agent is itself running in, if it's a tool."""
    return event(
        "tool_call",
        node_id=node_id,
        tool_node_id=tool_node_id,
        call_id=call_id,
        parent_call_id=parent_call_id,
        name=name,
        arguments=arguments,
    )


def tool_result(
    node_id: str,
    tool_node_id: str,
    call_id: str,
    *,
    output: Any = None,
    error: str | None = None,
) -> RunEvent:
    status = "failed" if error is not None else "succeeded"
    result = event(
        "tool_result",
        node_id=node_id,
        tool_node_id=tool_node_id,
        call_id=call_id,
        status=status,
        error=error,
    )
    if error is None:
        result["output"] = output
    return result


def node_finished(
    node_id: str,
    status: NodeStatus,
    *,
    output: Any = None,
    handles: list[str] | None = None,
    error: str | None = None,
) -> RunEvent:
    finished = event("node_finished", node_id=node_id, status=status, error=error)
    if status == "succeeded":
        # `output` is kept even when None ("succeeded without output").
        finished |= {"output": output, "handles": handles or []}
    return finished


def approval_requested(node_id: str, message: str, content: Any, allow_edit: bool) -> RunEvent:
    requested = event("approval_requested", node_id=node_id, message=message, allow_edit=allow_edit)
    return requested | {"content": content}  # kept even when None


def approval_decided(node_id: str, approved: bool, edited: bool) -> RunEvent:
    return event("approval_decided", node_id=node_id, approved=approved, edited=edited)


def run_paused(pending: list[str]) -> RunEvent:
    return event("run_paused", pending=pending)


def run_resumed() -> RunEvent:
    return event("run_resumed")


def run_finished(status: RunStatus, error: str | None = None) -> RunEvent:
    return event("run_finished", status=status, error=error)
