"""Node executors: the code that runs one node of a flow.

An executor is an async function registered for a node type:

    @executor(NodeType.OUTPUT_DISPLAY)
    async def show(ctx: NodeContext) -> NodeResult:
        return NodeResult(ctx.input)

It gets a `NodeContext` (the node, its resolved input, template rendering, token/log events) and
returns a `NodeResult`. Branch nodes choose which output handles deliver (`handles`); everything
else delivers on all of its outputs. Raise `NodeError` for failures users should read; any other
exception fails the node with a generic message (and is logged with its traceback).

Implementations live in `app/nodes/executors/` (one module per node type) and register on import.
Nodes attached to agents as tools run through `@tool` executors instead (app/engine/tools.py).
"""

import importlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.engine.compiler import ExecutionPlan
from app.engine.validation import FlowIssue
from app.nodes.catalog import get_spec
from app.schemas.node_types import NodeType

if TYPE_CHECKING:
    from app.engine.context import NodeContext


@dataclass(frozen=True)
class NodeResult:
    output: Any = None
    #: Output handles that deliver; None = all of the node's data outputs.
    handles: tuple[str, ...] | None = None


class NodeError(Exception):
    """A node failure with a message meant for the user (shown in the run panel)."""


class AwaitApproval(Exception):
    """Raised by an executor to stop and wait for a person (Approval Gate). The runner marks the
    node `waiting`, keeps the rest of the flow going, and pauses the run once nothing else can
    run; the reviewer's answer resumes it (Runner.decide)."""

    def __init__(self, message: str, content: Any, allow_edit: bool) -> None:
        super().__init__(message)
        self.message = message
        self.content = content
        self.allow_edit = allow_edit


Executor = Callable[["NodeContext"], Awaitable[NodeResult]]

_EXECUTORS: dict[NodeType, Executor] = {}
_loaded = False


def executor(node_type: NodeType) -> Callable[[Executor], Executor]:
    """Registers the decorated function as the executor for `node_type`."""

    def register(fn: Executor) -> Executor:
        if node_type in _EXECUTORS:
            raise RuntimeError(f"An executor for {node_type} is already registered")
        _EXECUTORS[node_type] = fn
        return fn

    return register


def load_executors() -> None:
    """Imports app/nodes/executors once, which registers every executor and tool."""
    global _loaded
    if not _loaded:
        _loaded = True
        importlib.import_module("app.nodes.executors")


def get_executor(node_type: NodeType) -> Executor | None:
    load_executors()
    return _EXECUTORS.get(node_type)


def runnable_types() -> frozenset[NodeType]:
    load_executors()
    return frozenset(_EXECUTORS)


def not_runnable_issues(plan: ExecutionPlan) -> list[FlowIssue]:
    """Nodes of `plan` this server can't execute: step types without an executor, tool nodes
    whose type has no tool implementation, and tools that can't work as they are configured (a
    Python Code node whose code doesn't parse). Empty when the run can start."""
    issues: list[FlowIssue] = []
    for node in plan.nodes.values():
        spec = get_spec(node.type)
        name = f"“{node.name}”"
        if node.role == "tool":
            from app.engine.tools import get_tool_kind  # tools builds on this module

            kind = get_tool_kind(node.type)
            if kind is None:
                issues.append(
                    FlowIssue(
                        id=f"not-runnable:{node.id}",
                        severity="error",
                        node_id=node.id,
                        message=f"{name}: {spec.label} nodes can't be used as tools yet — "
                        "this arrives in a later update",
                    )
                )
            elif kind.check is not None and (problem := kind.check(node)):
                issues.append(
                    FlowIssue(
                        id=f"not-runnable:{node.id}",
                        severity="error",
                        node_id=node.id,
                        message=f"{name}: {problem}",
                    )
                )
        elif get_executor(node.type) is None:
            issues.append(
                FlowIssue(
                    id=f"not-runnable:{node.id}",
                    severity="error",
                    node_id=node.id,
                    message=f"{name}: {spec.label} nodes can't run yet — they arrive in a later "
                    "update",
                )
            )
    return issues
