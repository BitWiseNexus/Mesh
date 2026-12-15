"""Python Code tool: the agent calls the node's `main(...)`, which runs in the sandbox
(app/sandbox — a throwaway Docker container without network or files).

The tool is described to the model from the code itself: main()'s parameters are the arguments
(typed by their annotations, optional when they have a default) and its docstring is the
description, unless the node has its own "Description for the agent".
"""

from typing import Any

from app.core.config import get_settings
from app.engine.compiler import PlannedNode
from app.engine.context import NodeContext
from app.engine.executor import NodeError, NodeResult
from app.engine.tools import tool
from app.sandbox import CodeProblem, SandboxError, SandboxFailure, inspect_code, run_python
from app.schemas.node_types import NodeType

DEFAULT_TIMEOUT_SECONDS = 30
#: Printed lines shown in the run's log.
MAX_LOGGED_LINES = 30
#: A call must end inside the agent's limit for one tool call, container start included.
HEADROOM_SECONDS = 20


def _code(node: PlannedNode) -> str:
    code = node.data.get("code")
    return code if isinstance(code, str) else ""


def _parameters(node: PlannedNode) -> dict[str, Any]:
    try:
        return inspect_code(_code(node)).parameters
    except CodeProblem:  # runs with such code are refused before they start (`_problem`)
        return {"type": "object", "properties": {}, "required": [], "additionalProperties": False}


def _describe(node: PlannedNode) -> str:
    try:
        doc = inspect_code(_code(node)).doc
    except CodeProblem:
        doc = None
    return doc or f"Run the “{node.name}” Python function and get what it returns."


def _problem(node: PlannedNode) -> str | None:
    if not _code(node).strip():
        return None  # "Code is required" is the editor's to report
    try:
        inspect_code(_code(node))
    except CodeProblem as exc:
        return str(exc)
    return None


def _timeout(ctx: NodeContext) -> int:
    value = ctx.data.get("timeout_seconds")
    chosen = value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0
    ceiling = max(1, get_settings().tool_timeout_seconds - HEADROOM_SECONDS)
    return min(chosen or DEFAULT_TIMEOUT_SECONDS, ceiling)


def _log_output(ctx: NodeContext, output: str) -> None:
    lines = [line for line in output.splitlines() if line.strip()]
    for line in lines[:MAX_LOGGED_LINES]:
        ctx.log(f"print: {line[:500]}")
    if len(lines) > MAX_LOGGED_LINES:
        ctx.log(f"… and {len(lines) - MAX_LOGGED_LINES} more printed lines")


@tool(NodeType.TOOL_PYTHON, parameters=_parameters, description=_describe, check=_problem)
async def python_code(ctx: NodeContext) -> NodeResult:
    code = _code(ctx.node)
    if not code.strip():
        raise NodeError("There is no code to run")
    arguments = ctx.input if isinstance(ctx.input, dict) else {}
    try:
        result = await run_python(code, arguments, time_limit=_timeout(ctx))
    except SandboxFailure as exc:
        _log_output(ctx, exc.output)
        if exc.traceback:
            ctx.log(exc.traceback.rstrip(), "warning")
        raise NodeError(str(exc)) from exc
    except SandboxError as exc:
        raise NodeError(str(exc)) from exc
    for note in result.notes:
        ctx.log(note)
    _log_output(ctx, result.output)
    return NodeResult(result.value)
