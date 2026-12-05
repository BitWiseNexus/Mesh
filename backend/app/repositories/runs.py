"""Firestore persistence for runs (context.md D2: status transitions and outputs, never tokens).

Document `runs/{run_id}`:
    owner_uid, flow_id, flow_name, flow_version, status, trigger_id, input, error,
    created_at, started_at, finished_at,
    pending_approvals: {node_id: {message, content_json, content_truncated, allow_edit,
                                  requested_at}}          (Approval Gates waiting; status paused)
    node_states: {node_id: {status, started_at, finished_at, error, handles,
                            output_json, output_truncated, calls, iteration}}
                 (a tool node's entry is its latest call; `calls` counts them)
    tool_calls: {call_id: {seq, node_id, tool_node_id, parent_call_id, name, status,
                           started_at, finished_at, arguments_json, arguments_truncated,
                           output_json, output_truncated, error}}
                (every tool call of the run's agents, for the run panel; `parent_call_id`: the
                 call it was made inside — a worker agent's own tool calls)
                 A step that runs again (a loop) keeps the calls of its latest pass only.
    tool_calls_truncated: true once more calls were made than are kept

Outputs are stored as JSON text (`output_json`): Firestore can't hold arrays inside arrays, and
indexing arbitrary output would waste writes (`node_states` and `tool_calls` are exempt from
indexing). Each output is capped, and so is their total, to stay well below Firestore's 1 MiB
document limit; a capped output keeps a text preview and `output_truncated: true`. Tool calls have
their own, smaller caps and total: they're a trace, the outputs that matter are the steps'.

A paused run's checkpoint (everything needed to resume, incl. the flow as it was) lives in
`runs/{run_id}/state/checkpoint` as zlib-compressed JSON bytes — not readable by clients (rules
default-deny), and outside the run document so its size doesn't count against it.
"""

import asyncio
import json
import logging
import zlib
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from google.cloud import firestore
from google.cloud.firestore_v1 import FieldFilter
from google.cloud.firestore_v1.field_path import FieldPath

from app.core.errors import ApiError, ConflictError, NotFoundError
from app.engine.events import SETTLED_RUN_STATUSES, RunEvent
from app.schemas.runs import (
    NodeRunState,
    PendingApproval,
    PendingApprovalItem,
    RunInfo,
    RunSummary,
    ToolCallRecord,
)

logger = logging.getLogger(__name__)

COLLECTION = "runs"
#: Characters of one node's output kept in the run document.
OUTPUT_MAX_CHARS = 20_000
#: Characters of output kept per run in total.
RUN_OUTPUT_BUDGET = 600_000
#: Tool calls kept per run; later ones still run and stream, but aren't stored.
MAX_RECORDED_CALLS = 200
#: Characters kept of one tool call's arguments, and of its result (or error).
CALL_ARGUMENTS_MAX_CHARS = 2_000
CALL_OUTPUT_MAX_CHARS = 8_000
#: Characters kept for all tool calls of a run together.
RUN_CALLS_BUDGET = 200_000
INTERRUPTED = "The run was interrupted because the server restarted."
SUMMARY_FIELDS = [
    "flow_name",
    "flow_version",
    "status",
    "trigger_id",
    "error",
    "created_at",
    "started_at",
    "finished_at",
]
#: Deletes per Firestore batch (the limit is 500 writes; each run can take two).
DELETE_BATCH = 200
#: Compressed checkpoint size limit (a Firestore document holds at most 1 MiB).
MAX_CHECKPOINT_BYTES = 950_000


class RunNotFoundError(NotFoundError):
    code = "run_not_found"
    message = "Run not found."


class RunNotPausedError(ConflictError):
    code = "run_not_paused"
    message = "This run isn't waiting for an approval (it may have been answered already)."


class ApprovalNotFoundError(NotFoundError):
    code = "approval_not_found"
    message = "That step isn't waiting for an approval."


class EditNotAllowedError(ApiError):
    status_code = 422
    code = "edit_not_allowed"
    message = "This Approval Gate doesn't let reviewers change the content."


class CheckpointTooLargeError(Exception):
    """The run's state is too big to save while it waits."""


def _clip(value: Any, limit: int) -> tuple[str, bool]:
    """`value` as JSON text if that fits in `limit` characters; otherwise a text preview of it.
    Returns (text, whether it was cut)."""
    encoded = json.dumps(value, ensure_ascii=False, default=str)
    if len(encoded) <= limit:
        return encoded, False
    preview = value if isinstance(value, str) else encoded
    return preview[: max(limit, 0)], True


def _unclip(text: str | None, truncated: bool) -> Any:
    return text if truncated or text is None else json.loads(text)


def _encode_content(content: Any) -> dict[str, Any]:
    stored, truncated = _clip(content, OUTPUT_MAX_CHARS)
    return {"content_json": stored, "content_truncated": truncated}


def _pending(raw: dict[str, Any] | None) -> list[PendingApproval]:
    items = []
    for node_id, entry in (raw or {}).items():
        truncated = entry.get("content_truncated", False)
        items.append(
            PendingApproval(
                node_id=node_id,
                message=entry.get("message", ""),
                content=_unclip(entry.get("content_json"), truncated),
                content_truncated=truncated,
                allow_edit=entry.get("allow_edit", False),
                requested_at=entry["requested_at"],
            )
        )
    return sorted(items, key=lambda a: a.requested_at)


def _node_state(raw: dict[str, Any]) -> NodeRunState:
    truncated = raw.get("output_truncated", False)
    return NodeRunState(
        status=raw["status"],
        started_at=raw.get("started_at"),
        finished_at=raw.get("finished_at"),
        output=_unclip(raw.get("output_json"), truncated),
        output_truncated=truncated,
        error=raw.get("error"),
        handles=raw.get("handles"),
        calls=raw.get("calls"),
        iteration=raw.get("iteration"),
    )


def _tool_calls(raw: dict[str, Any] | None) -> list[ToolCallRecord]:
    """The run's tool calls, in the order they were made."""
    entries = sorted(
        (raw or {}).items(), key=lambda item: (item[1]["started_at"], item[1].get("seq", 0))
    )
    return [
        ToolCallRecord(
            call_id=call_id,
            node_id=entry["node_id"],
            tool_node_id=entry.get("tool_node_id", ""),
            parent_call_id=entry.get("parent_call_id"),
            name=entry.get("name", ""),
            arguments=_unclip(entry.get("arguments_json"), entry.get("arguments_truncated", False)),
            arguments_truncated=entry.get("arguments_truncated", False),
            status=entry["status"],
            output=_unclip(entry.get("output_json"), entry.get("output_truncated", False)),
            output_truncated=entry.get("output_truncated", False),
            error=entry.get("error"),
            started_at=entry["started_at"],
            finished_at=entry.get("finished_at"),
        )
        for call_id, entry in entries
    ]


def _to_info(run_id: str, data: dict[str, Any]) -> RunInfo:
    return RunInfo(
        run_id=run_id,
        flow_id=data["flow_id"],
        flow_name=data.get("flow_name", ""),
        flow_version=data["flow_version"],
        status=data["status"],
        trigger_id=data["trigger_id"],
        input=data.get("input"),
        error=data.get("error"),
        created_at=data["created_at"],
        started_at=data.get("started_at"),
        finished_at=data.get("finished_at"),
        node_states={k: _node_state(v) for k, v in (data.get("node_states") or {}).items()},
        pending_approvals=_pending(data.get("pending_approvals")),
        tool_calls=_tool_calls(data.get("tool_calls")),
        tool_calls_truncated=data.get("tool_calls_truncated", False),
    )


class RunRepository:
    def __init__(self, db: firestore.AsyncClient) -> None:
        self._db = db
        self._collection = db.collection(COLLECTION)

    def _flow_query(self, owner_uid: str, flow_id: str) -> Any:
        return self._collection.where(filter=FieldFilter("owner_uid", "==", owner_uid)).where(
            filter=FieldFilter("flow_id", "==", flow_id)
        )

    async def list_for_flow(
        self, owner_uid: str, flow_id: str, *, limit: int, live: Callable[[str], bool]
    ) -> list[RunSummary]:
        """The flow's runs, newest first. Needs the composite index (owner_uid, flow_id,
        created_at desc) in firebase/firestore.indexes.json. Runs that claim to be active but
        aren't `live` show as interrupted (they're marked so when opened, see `get`)."""
        query = (
            self._flow_query(owner_uid, flow_id)
            .order_by("created_at", direction=firestore.Query.DESCENDING)
            .select(SUMMARY_FIELDS)
            .limit(limit)
        )
        summaries = []
        async for snapshot in query.stream():
            data = snapshot.to_dict()
            if data["status"] not in SETTLED_RUN_STATUSES and not live(snapshot.id):
                data |= {"status": "failed", "error": INTERRUPTED}
            summaries.append(RunSummary(run_id=snapshot.id, **data))
        return summaries

    async def delete_for_flow(self, owner_uid: str, flow_id: str) -> int:
        """Deletes every run of the flow; returns how many."""
        deleted = 0
        while True:
            snapshots = [
                s
                async for s in self._flow_query(owner_uid, flow_id)
                .limit(DELETE_BATCH)
                .select([])
                .stream()
            ]
            if not snapshots:
                return deleted
            batch = self._db.batch()
            for snapshot in snapshots:
                batch.delete(self._checkpoint_ref(snapshot.id))
                batch.delete(snapshot.reference)
            await batch.commit()
            deleted += len(snapshots)

    async def create(
        self,
        *,
        owner_uid: str,
        flow_id: str,
        flow_version: int,
        trigger_id: str,
        input: str | None,
        flow_name: str = "",
    ) -> RunInfo:
        ref = self._collection.document()
        data = {
            "owner_uid": owner_uid,
            "flow_id": flow_id,
            "flow_name": flow_name,
            "flow_version": flow_version,
            "status": "queued",
            "trigger_id": trigger_id,
            "input": input,
            "error": None,
            "created_at": datetime.now(UTC),
            "started_at": None,
            "finished_at": None,
            "node_states": {},
            "pending_approvals": {},
            "tool_calls": {},
        }
        await ref.create(data)
        return _to_info(ref.id, data)

    async def update(self, run_id: str, fields: dict[str, Any]) -> None:
        await self._collection.document(run_id).update(fields)

    async def get(self, owner_uid: str, run_id: str, *, live: bool) -> RunInfo:
        """The caller's run. `live`: whether this process is executing it — a run that claims to
        be active but isn't live was cut off by a restart, and is marked as failed."""
        snapshot = await self._collection.document(run_id).get()
        # Someone else's run is reported exactly like a missing one.
        if not snapshot.exists or snapshot.get("owner_uid") != owner_uid:
            raise RunNotFoundError()
        data = snapshot.to_dict()
        if not live and data["status"] not in SETTLED_RUN_STATUSES:
            fields = {"status": "failed", "error": INTERRUPTED, "finished_at": datetime.now(UTC)}
            await self.update(run_id, fields)
            data |= fields
        return _to_info(run_id, data)

    # ── Paused runs ─────────────────────────────────────────────────────────

    def _checkpoint_ref(self, run_id: str) -> Any:
        return self._collection.document(run_id).collection("state").document("checkpoint")

    async def save_checkpoint(self, run_id: str, checkpoint: dict[str, Any]) -> None:
        data = zlib.compress(json.dumps(checkpoint, ensure_ascii=False, default=str).encode())
        if len(data) > MAX_CHECKPOINT_BYTES:
            raise CheckpointTooLargeError(
                f"the run's state is {len(data) // 1000} kB compressed (at most "
                f"{MAX_CHECKPOINT_BYTES // 1000} kB can be kept while it waits)"
            )
        await self._checkpoint_ref(run_id).set({"data": data, "saved_at": datetime.now(UTC)})

    async def load_checkpoint(self, run_id: str) -> dict[str, Any] | None:
        snapshot = await self._checkpoint_ref(run_id).get()
        if not snapshot.exists:
            return None
        return json.loads(zlib.decompress(snapshot.get("data")))

    async def delete_checkpoint(self, run_id: str) -> None:
        await self._checkpoint_ref(run_id).delete()

    async def claim_for_resume(
        self, owner_uid: str, run_id: str, node_id: str, *, edited: bool
    ) -> None:
        """Atomically moves a paused run to `running` for answering `node_id`'s approval — so a
        double click or a second tab can't resume it twice."""
        ref = self._collection.document(run_id)

        @firestore.async_transactional
        async def claim(transaction: Any) -> None:
            snapshot = await ref.get(transaction=transaction)
            if not snapshot.exists or snapshot.get("owner_uid") != owner_uid:
                raise RunNotFoundError()
            data = snapshot.to_dict()
            if data["status"] != "paused":
                raise RunNotPausedError()
            request = (data.get("pending_approvals") or {}).get(node_id)
            if request is None:
                raise ApprovalNotFoundError()
            if edited and not request.get("allow_edit"):
                raise EditNotAllowedError()
            transaction.update(ref, {"status": "running"})

        await claim(self._db.transaction())

    async def cancel_paused(self, owner_uid: str, run_id: str) -> bool:
        """Stops a paused run (its approvals are dropped). False if it isn't paused."""
        ref = self._collection.document(run_id)

        @firestore.async_transactional
        async def cancel(transaction: Any) -> bool:
            snapshot = await ref.get(transaction=transaction)
            if not snapshot.exists or snapshot.get("owner_uid") != owner_uid:
                raise RunNotFoundError()
            if snapshot.get("status") != "paused":
                return False
            transaction.update(
                ref,
                {
                    "status": "cancelled",
                    "finished_at": datetime.now(UTC),
                    "pending_approvals": {},
                },
            )
            return True

        cancelled = await cancel(self._db.transaction())
        if cancelled:
            await self.delete_checkpoint(run_id)
        return cancelled

    async def list_pending_approvals(self, owner_uid: str) -> list[PendingApprovalItem]:
        """Everything waiting for the owner, oldest first (equality filters only: no composite
        index needed)."""
        query = self._collection.where(filter=FieldFilter("owner_uid", "==", owner_uid)).where(
            filter=FieldFilter("status", "==", "paused")
        )
        items: list[PendingApprovalItem] = []
        async for snapshot in query.stream():
            data = snapshot.to_dict()
            for approval in _pending(data.get("pending_approvals")):
                items.append(
                    PendingApprovalItem(
                        run_id=snapshot.id,
                        flow_id=data["flow_id"],
                        flow_name=data.get("flow_name", ""),
                        node_id=approval.node_id,
                        message=approval.message,
                        requested_at=approval.requested_at,
                    )
                )
        return sorted(items, key=lambda i: i.requested_at)


class RunRecorder:
    """Persists a run's events as they happen. `record` never blocks the runner: updates are
    merged in memory and written by one background task, in order; `close` flushes them."""

    def __init__(self, repository: RunRepository, run_id: str) -> None:
        self._repository = repository
        self._run_id = run_id
        self._nodes: dict[str, dict[str, Any]] = {}
        self._pending: dict[str, Any] = {}
        self._output_budget = RUN_OUTPUT_BUDGET
        #: Characters of each node's stored output (given back when it's replaced).
        self._output_sizes: dict[str, int] = {}
        #: The tool calls kept, by call id; a call always comes after the call it was made in.
        self._calls: dict[str, dict[str, Any]] = {}
        self._calls_budget = RUN_CALLS_BUDGET
        #: Characters each kept call takes from the budget (given back when it's dropped).
        self._call_sizes: dict[str, int] = {}
        self._call_seq = 0
        self._wake = asyncio.Event()
        self._closing = False
        self._worker = asyncio.create_task(self._write_loop(), name=f"run-recorder:{run_id}")

    def record(self, event: RunEvent) -> None:
        kind = event["type"]
        at = datetime.fromisoformat(event["at"])
        if kind == "run_started":
            self._pending |= {"status": "running", "started_at": at}
        elif kind == "node_started":
            # A node in a loop starts again: its entry describes the latest pass, and so do
            # its tool calls.
            self._release_output(event["node_id"])
            self._forget_calls(event["node_id"])
            state: dict[str, Any] = {"status": "running", "started_at": at}
            if event.get("iteration"):
                state["iteration"] = event["iteration"]
            self._set_node(event["node_id"], state)
        elif kind == "node_finished":
            state = {**self._nodes.get(event["node_id"], {}), "status": event["status"]}
            state["finished_at"] = at
            if event.get("error"):
                state["error"] = event["error"]
            if event["status"] == "succeeded":
                state["handles"] = event.get("handles", [])
                state |= self._encode_output(event["node_id"], event.get("output"))
            self._set_node(event["node_id"], state)
        elif kind == "tool_call":
            self._record_call(event, at)
            # A tool node's state is its latest call (+ how many calls it got). No tool node:
            # the model called a tool that doesn't exist.
            if tool_id := event["tool_node_id"]:
                previous = self._nodes.get(tool_id, {})
                self._release_output(tool_id)
                self._set_node(
                    tool_id,
                    {"status": "running", "started_at": at, "calls": previous.get("calls", 0) + 1},
                )
        elif kind == "tool_result":
            self._record_result(event, at)
            if tool_id := event["tool_node_id"]:
                state = {**self._nodes.get(tool_id, {}), "status": event["status"]}
                state["finished_at"] = at
                state.pop("output_json", None)
                state.pop("error", None)
                if event.get("error"):
                    state["error"] = event["error"]
                else:
                    state |= self._encode_output(tool_id, event.get("output"))
                self._set_node(tool_id, state)
        elif kind == "approval_requested":
            node_id = event["node_id"]
            self._set_node(node_id, {**self._nodes.get(node_id, {}), "status": "waiting"})
            self._pending[FieldPath("pending_approvals", node_id).to_api_repr()] = {
                "message": event.get("message", ""),
                "allow_edit": event.get("allow_edit", False),
                "requested_at": at,
                **_encode_content(event.get("content")),
            }
        elif kind == "approval_decided":
            path = FieldPath("pending_approvals", event["node_id"]).to_api_repr()
            self._pending[path] = firestore.DELETE_FIELD
        elif kind == "run_paused":
            self._pending |= {"status": "paused"}
        elif kind == "run_resumed":
            self._pending |= {"status": "running", "error": None, "finished_at": None}
        elif kind == "run_finished":
            # Steps cut short are reported by the runner; what they were calling isn't.
            for call_id, call in list(self._calls.items()):
                if call["status"] == "running":
                    self._set_call(call_id, {**call, "status": "cancelled", "finished_at": at})
            for node_id, state in list(self._nodes.items()):
                if state.get("calls") and state["status"] == "running":
                    self._set_node(node_id, {**state, "status": "cancelled", "finished_at": at})
            # Firestore rejects writing a field and one of its subfields in the same update.
            for key in [k for k in self._pending if k.startswith("pending_approvals.")]:
                del self._pending[key]
            self._pending |= {
                "status": event["status"],
                "error": event.get("error"),
                "finished_at": at,
                # A run that stops while gates wait (failure elsewhere, Stop) drops them.
                "pending_approvals": {},
            }
        else:
            return  # tokens and logs are stream-only
        self._wake.set()

    def _set_node(self, node_id: str, state: dict[str, Any]) -> None:
        self._nodes[node_id] = state
        # The whole entry, so a later write of the same node simply replaces it.
        self._pending[FieldPath("node_states", node_id).to_api_repr()] = state

    def _set_call(self, call_id: str, call: dict[str, Any]) -> None:
        self._calls[call_id] = call
        self._pending[FieldPath("tool_calls", call_id).to_api_repr()] = call

    def _charge_call(self, call_id: str, characters: int) -> None:
        self._calls_budget -= characters
        self._call_sizes[call_id] = self._call_sizes.get(call_id, 0) + characters

    def _clip_call(self, call_id: str, value: Any, limit: int) -> tuple[str, bool]:
        stored, truncated = _clip(value, min(limit, self._calls_budget))
        self._charge_call(call_id, len(stored))
        return stored, truncated

    def _forget_calls(self, node_id: str) -> None:
        """Drops the calls step `node_id` made in its earlier pass, with everything made inside
        them (which makes room for the new pass's)."""
        gone: set[str] = set()
        for call_id, call in self._calls.items():
            parent = call.get("parent_call_id")
            if parent in gone or (parent is None and call["node_id"] == node_id):
                gone.add(call_id)
        for call_id in gone:
            del self._calls[call_id]
            self._calls_budget += self._call_sizes.pop(call_id, 0)
            self._pending[FieldPath("tool_calls", call_id).to_api_repr()] = firestore.DELETE_FIELD

    def _record_call(self, event: RunEvent, at: datetime) -> None:
        call_id, parent = event["call_id"], event.get("parent_call_id")
        # Past the cap — or inside a call that was: it would have nothing to hang from.
        if len(self._calls) >= MAX_RECORDED_CALLS or (parent and parent not in self._calls):
            self._pending["tool_calls_truncated"] = True
            return
        arguments, truncated = self._clip_call(
            call_id, event.get("arguments"), CALL_ARGUMENTS_MAX_CHARS
        )
        self._call_seq += 1
        call = {
            "seq": self._call_seq,
            "node_id": event["node_id"],
            "tool_node_id": event["tool_node_id"],
            "name": event["name"],
            "status": "running",
            "started_at": at,
            "arguments_json": arguments,
            "arguments_truncated": truncated,
        }
        if parent:
            call["parent_call_id"] = parent
        self._set_call(call_id, call)

    def _record_result(self, event: RunEvent, at: datetime) -> None:
        call_id = event["call_id"]
        call = self._calls.get(call_id)
        if call is None:
            return  # not kept (see _record_call)
        call = {**call, "status": event["status"], "finished_at": at}
        if event.get("error"):
            kept = event["error"][: max(min(CALL_OUTPUT_MAX_CHARS, self._calls_budget), 0)]
            self._charge_call(call_id, len(kept))
            call["error"] = kept or "…"
        else:
            output, truncated = self._clip_call(call_id, event.get("output"), CALL_OUTPUT_MAX_CHARS)
            call |= {"output_json": output, "output_truncated": truncated}
        self._set_call(call_id, call)

    def _release_output(self, node_id: str) -> None:
        self._output_budget += self._output_sizes.pop(node_id, 0)

    def _encode_output(self, node_id: str, output: Any) -> dict[str, Any]:
        self._release_output(node_id)
        stored, truncated = _clip(output, min(OUTPUT_MAX_CHARS, self._output_budget))
        self._output_budget -= len(stored)
        self._output_sizes[node_id] = len(stored)
        return {"output_json": stored, "output_truncated": truncated}

    async def _write_loop(self) -> None:
        while True:
            await self._wake.wait()
            self._wake.clear()
            while self._pending:
                batch, self._pending = self._pending, {}
                await self._write(batch)
            if self._closing:
                return

    async def _write(self, batch: dict[str, Any], attempts: int = 3) -> None:
        for attempt in range(attempts):
            try:
                await self._repository.update(self._run_id, batch)
                return
            except Exception:
                logger.exception("Couldn't record run %s (attempt %d)", self._run_id, attempt + 1)
                await asyncio.sleep(0.5 * 2**attempt)
        # Give up on this batch; later writes replace whole node entries, so they still converge.

    async def close(self) -> None:
        self._closing = True
        self._wake.set()
        await self._worker
