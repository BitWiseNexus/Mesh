from app.engine.context import NodeContext
from app.engine.executor import NodeResult, executor
from app.schemas.node_types import NodeType


@executor(NodeType.OUTPUT_DISPLAY)
async def output_display(ctx: NodeContext) -> NodeResult:
    """Shows a value in the run panel: “What to show” when it's filled in (a single reference
    keeps its value as it is, e.g. an object), otherwise the node's input, unchanged."""
    value = ctx.data.get("value")
    if isinstance(value, str) and value.strip():
        return NodeResult(ctx.value(value))
    return NodeResult(ctx.input)
