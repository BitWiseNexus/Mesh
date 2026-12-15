/**
 * The editor's current run: live node statuses, streamed text, outputs and a log, built from the
 * run's event stream (`applyRunEvent`, pure). Separate from the flow store: runs aren't content
 * (no undo, no autosave) and token updates must not touch the graph.
 */
import { create } from "zustand";

import type { NodeRunStatus, RunEvent, RunInfo, RunStatus } from "@/lib/runs-api";

/** One tool call of an agent. Calls form a tree: a worker agent's own calls hang from the call
 *  it is answering. */
export interface ToolCallRun {
  callId: string;
  /** The agent that made the call. */
  nodeId: string;
  /** The node that ran as the tool ("" if the model named a tool that doesn't exist). */
  toolNodeId: string;
  /** The call this one was made inside; none when a step made it. */
  parentCallId?: string;
  name: string;
  arguments: unknown;
  /** `cancelled`: the run ended while the tool was still working. */
  status: "running" | "succeeded" | "failed" | "cancelled";
  /** Text the tool streamed while working (agents used as tools). */
  text: string;
  output?: unknown;
  outputTruncated?: boolean;
  error?: string;
  startedAt?: string;
  finishedAt?: string;
}

export interface NodeRun {
  status: NodeRunStatus;
  /** Text streamed so far (agents). */
  text: string;
  output?: unknown;
  outputTruncated?: boolean;
  error?: string;
  /** Output handles that delivered (others were skipped). */
  handles?: string[];
  startedAt?: string;
  finishedAt?: string;
  /** Tools: how often they were called. */
  calls?: number;
  /** Steps inside a loop: the current (or last) pass. */
  iteration?: number;
}

export interface RunLogEntry {
  at: string;
  level: "info" | "warning" | "error";
  nodeId?: string;
  message: string;
}

export type RunPhase = "idle" | "starting" | RunStatus;

/** An Approval Gate of this run waiting for a reviewer. */
export interface ApprovalRequest {
  message: string;
  content: unknown;
  /** `content` is only a text preview (too long to keep): it can't be edited. */
  contentTruncated: boolean;
  allowEdit: boolean;
  requestedAt: string;
}

export interface RunState {
  /** Flow the run belongs to (a run is cleared when another flow opens). */
  flowId: string | null;
  runId: string | null;
  phase: RunPhase;
  error: string | null;
  /** Why a run that never started was refused, one reason per node (shown under `error`). */
  errorDetails: string[];
  /** Every node that took part: steps, and tools (their latest call, for the canvas). */
  nodes: Record<string, NodeRun>;
  /** The steps, in the order they started. Tools aren't listed: see `calls`. */
  order: string[];
  /** The agents' tool calls, by call id. */
  calls: Record<string, ToolCallRun>;
  /** Call ids in the order the calls were made (a call always comes after its parent). */
  callOrder: string[];
  /** A stored run that kept only part of its tool calls. */
  callsTruncated: boolean;
  log: RunLogEntry[];
  startedAt: string | null;
  finishedAt: string | null;
  /** When the run was created, and from which saved version of the flow. */
  createdAt: string | null;
  flowVersion: number | null;
  /** Opened from the run history (not started in this session). */
  fromHistory: boolean;
  /** Counts runs shown (started or opened); the panel starts each one on its Output tab. */
  view: number;
  /** Approval Gates waiting for a reviewer, by node id (phase `paused`). */
  approvals: Record<string, ApprovalRequest>;
  panelOpen: boolean;
}

export const IDLE_RUN: RunState = {
  flowId: null,
  runId: null,
  phase: "idle",
  error: null,
  errorDetails: [],
  nodes: {},
  order: [],
  calls: {},
  callOrder: [],
  callsTruncated: false,
  log: [],
  startedAt: null,
  finishedAt: null,
  createdAt: null,
  flowVersion: null,
  fromHistory: false,
  view: 0,
  approvals: {},
  panelOpen: false,
};

export const isRunActive = (phase: RunPhase) =>
  phase === "starting" || phase === "queued" || phase === "running";

const FINISHED_LABEL: Record<string, string> = {
  succeeded: "finished",
  failed: "failed",
  skipped: "skipped (its branch wasn't taken)",
  cancelled: "stopped",
};

/** The state after `event`. Pure, so it's easy to test and cheap to replay. */
export function applyRunEvent(state: RunState, event: RunEvent): RunState {
  const node = (id: string): NodeRun => state.nodes[id] ?? { status: "pending", text: "" };
  const withNode = (id: string, patch: Partial<NodeRun>, entry?: RunLogEntry): RunState => ({
    ...state,
    nodes: { ...state.nodes, [id]: { ...node(id), ...patch } },
    order: state.order.includes(id) ? state.order : [...state.order, id],
    log: entry ? [...state.log, entry] : state.log,
  });

  switch (event.type) {
    case "run_started":
      return {
        ...state,
        phase: "running",
        startedAt: event.at,
        log: [...state.log, { at: event.at, level: "info", message: "Run started" }],
      };
    case "node_started":
      // A step in a loop starts again: it shows its latest pass, and so do its calls.
      return withoutCallsOf(
        withNode(
          event.node_id,
          { status: "running", startedAt: event.at, text: "", iteration: event.iteration },
          { at: event.at, level: "info", nodeId: event.node_id, message: "started" },
        ),
        event.node_id,
      );
    case "token": {
      if (event.call_id) {
        // A tool at work (a worker agent): the text belongs to that call, not to the node —
        // the same worker can be answering several calls at once.
        const call = state.calls[event.call_id];
        if (!call) return state;
        return {
          ...state,
          calls: { ...state.calls, [call.callId]: { ...call, text: call.text + event.text } },
        };
      }
      return {
        ...state,
        nodes: {
          ...state.nodes,
          [event.node_id]: { ...node(event.node_id), text: node(event.node_id).text + event.text },
        },
      };
    }
    case "log":
      return {
        ...state,
        log: [
          ...state.log,
          { at: event.at, level: event.level, nodeId: event.node_id, message: event.message },
        ],
      };
    case "tool_call": {
      const call: ToolCallRun = {
        callId: event.call_id,
        nodeId: event.node_id,
        toolNodeId: event.tool_node_id,
        ...(event.parent_call_id ? { parentCallId: event.parent_call_id } : {}),
        name: event.name,
        arguments: event.arguments,
        status: "running",
        text: "",
        startedAt: event.at,
      };
      const withCall: RunState = {
        ...state,
        calls: { ...state.calls, [call.callId]: call },
        callOrder: [...state.callOrder, call.callId],
        log: [
          ...state.log,
          { at: event.at, level: "info", nodeId: event.node_id, message: `calls ${event.name}` },
        ],
      };
      if (!event.tool_node_id) return withCall;
      return patchNode(withCall, event.tool_node_id, {
        status: "running",
        startedAt: event.at,
        finishedAt: undefined,
        output: undefined,
        error: undefined,
        calls: (node(event.tool_node_id).calls ?? 0) + 1,
      });
    }
    case "tool_result": {
      const call = state.calls[event.call_id];
      const name = call?.name ?? "tool";
      const result = event.status === "succeeded" ? { output: event.output } : { error: event.error };
      const withResult: RunState = {
        ...state,
        calls: call
          ? {
              ...state.calls,
              [call.callId]: { ...call, status: event.status, finishedAt: event.at, ...result },
            }
          : state.calls,
        log: [
          ...state.log,
          {
            at: event.at,
            level: event.status === "failed" ? "warning" : "info",
            nodeId: event.node_id,
            message: event.status === "failed" ? `${name} failed: ${event.error}` : `${name} returned`,
          },
        ],
      };
      if (!event.tool_node_id) return withResult;
      return patchNode(withResult, event.tool_node_id, {
        status: event.status,
        finishedAt: event.at,
        output: event.status === "succeeded" ? event.output : undefined,
        error: event.error,
      });
    }
    case "node_finished":
      return withNode(
        event.node_id,
        {
          status: event.status,
          finishedAt: event.at,
          ...(event.status === "succeeded" ? { output: event.output, handles: event.handles } : {}),
          ...(event.error ? { error: event.error } : {}),
        },
        {
          at: event.at,
          level: event.status === "failed" ? "error" : "info",
          nodeId: event.node_id,
          message: event.error
            ? `${FINISHED_LABEL.failed}: ${event.error}`
            : FINISHED_LABEL[event.status],
        },
      );
    case "run_finished":
      return {
        ...state,
        // Steps cut short were reported as they stopped; what they were calling wasn't.
        ...settled(state.nodes, state.calls, event.at),
        phase: event.status,
        error: event.error ?? null,
        finishedAt: event.at,
        log: [
          ...state.log,
          {
            at: event.at,
            level: event.status === "failed" ? "error" : "info",
            message:
              event.status === "succeeded"
                ? "Run finished"
                : event.status === "cancelled"
                  ? "Run stopped"
                  : (event.error ?? "Run failed"),
          },
        ],
      };
    case "approval_requested": {
      const next = withNode(
        event.node_id,
        { status: "waiting" },
        { at: event.at, level: "info", nodeId: event.node_id, message: "waiting for approval" },
      );
      return {
        ...next,
        approvals: {
          ...state.approvals,
          [event.node_id]: {
            message: event.message,
            content: event.content,
            contentTruncated: false,
            allowEdit: event.allow_edit,
            requestedAt: event.at,
          },
        },
      };
    }
    case "approval_decided": {
      const approvals = { ...state.approvals };
      delete approvals[event.node_id];
      return {
        ...state,
        approvals,
        log: [
          ...state.log,
          {
            at: event.at,
            level: "info",
            nodeId: event.node_id,
            message: `${event.approved ? "approved" : "rejected"} by the reviewer${event.edited ? " (edited)" : ""}`,
          },
        ],
      };
    }
    case "run_paused":
      return {
        ...state,
        phase: "paused",
        log: [...state.log, { at: event.at, level: "info", message: "Waiting for approval" }],
      };
    case "run_resumed":
      return {
        ...state,
        phase: "running",
        error: null,
        finishedAt: null,
        log: [...state.log, { at: event.at, level: "info", message: "Run resumed" }],
      };
    case "snapshot":
      return fromRunInfo(state, event.run);
  }
}

/** `patch` applied to tool node `id`: its state for the canvas (it isn't a step of its own). */
function patchNode(state: RunState, id: string, patch: Partial<NodeRun>): RunState {
  const current = state.nodes[id] ?? { status: "pending" as const, text: "" };
  return { ...state, nodes: { ...state.nodes, [id]: { ...current, ...patch } } };
}

/** `state` without the calls step `nodeId` made, and everything made inside them. */
function withoutCallsOf(state: RunState, nodeId: string): RunState {
  const gone = new Set<string>();
  for (const id of state.callOrder) {
    const call = state.calls[id];
    if (call.parentCallId ? gone.has(call.parentCallId) : call.nodeId === nodeId) gone.add(id);
  }
  if (gone.size === 0) return state;
  const callOrder = state.callOrder.filter((id) => !gone.has(id));
  return { ...state, callOrder, calls: Object.fromEntries(callOrder.map((id) => [id, state.calls[id]])) };
}

/** `items` with whatever was still running marked as stopped. */
function stopRunning<T extends NodeRun | ToolCallRun>(items: Record<string, T>, at?: string) {
  if (!Object.values(items).some((item) => item.status === "running")) return items;
  return Object.fromEntries(
    Object.entries(items).map(([id, item]) => [
      id,
      item.status === "running" ? { ...item, status: "cancelled", finishedAt: at } : item,
    ]),
  ) as Record<string, T>;
}

/** Nodes and calls with nothing left running: for a run that has ended. */
const settled = (
  nodes: Record<string, NodeRun>,
  calls: Record<string, ToolCallRun>,
  at: string | undefined,
): Pick<RunState, "nodes" | "calls"> => ({
  nodes: stopRunning(nodes, at),
  calls: stopRunning(calls, at),
});

const SETTLED: ReadonlySet<RunStatus> = new Set(["succeeded", "failed", "cancelled"]);

const timeOf = (iso: string | null | undefined) => (iso ? Date.parse(iso) : NaN);

/** The state of a run from its stored record (when the live stream is no longer available). */
export function fromRunInfo(state: RunState, run: RunInfo): RunState {
  const ids = Object.keys(run.node_states).sort((a, b) =>
    (run.node_states[a].started_at ?? "").localeCompare(run.node_states[b].started_at ?? ""),
  );
  let calls: Record<string, ToolCallRun> = {};
  for (const c of run.tool_calls ?? []) {
    // A call hangs from the call it was made in, or from its step's latest pass. (The server
    // drops a looped step's earlier calls itself, except across a pause for approval.)
    const attached = c.parent_call_id
      ? c.parent_call_id in calls
      : !(timeOf(c.started_at) < timeOf(run.node_states[c.node_id]?.started_at));
    if (!attached) continue;
    calls[c.call_id] = {
      callId: c.call_id,
      nodeId: c.node_id,
      toolNodeId: c.tool_node_id,
      ...(c.parent_call_id ? { parentCallId: c.parent_call_id } : {}),
      name: c.name,
      arguments: c.arguments,
      status: c.status,
      // Streamed text isn't stored; a finished worker's reply is the call's output.
      text: c.status === "succeeded" && typeof c.output === "string" ? c.output : "",
      output: c.output ?? undefined,
      outputTruncated: c.output_truncated,
      error: c.error ?? undefined,
      startedAt: c.started_at,
      finishedAt: c.finished_at ?? undefined,
    };
  }
  const callOrder = Object.keys(calls);
  // Runs recorded before calls were kept list their tools as rows of their own, as they did.
  const nested = (run.tool_calls ?? []).length > 0;
  const order = ids.filter((id) => !(nested && run.node_states[id].calls));
  let nodes: Record<string, NodeRun> = {};
  for (const id of ids) {
    const s = run.node_states[id];
    nodes[id] = {
      status: s.status,
      // Streamed text isn't stored; a finished agent's reply is its output.
      text: s.status === "succeeded" && typeof s.output === "string" ? s.output : "",
      output: s.output,
      outputTruncated: s.output_truncated,
      error: s.error ?? undefined,
      handles: s.handles ?? undefined,
      startedAt: s.started_at ?? undefined,
      finishedAt: s.finished_at ?? undefined,
      ...(s.calls ? { calls: s.calls } : {}),
      ...(s.iteration ? { iteration: s.iteration } : {}),
    };
  }
  // A run that ended without saying what became of a node or call (the server restarted).
  if (SETTLED.has(run.status)) ({ nodes, calls } = settled(nodes, calls, run.finished_at ?? undefined));
  return {
    ...state,
    runId: run.run_id,
    phase: run.status,
    error: run.error,
    nodes,
    order,
    calls,
    callOrder,
    callsTruncated: run.tool_calls_truncated ?? false,
    startedAt: run.started_at,
    finishedAt: run.finished_at,
    createdAt: run.created_at,
    flowVersion: run.flow_version,
    approvals: Object.fromEntries(
      (run.pending_approvals ?? []).map((a) => [
        a.node_id,
        {
          message: a.message,
          content: a.content,
          contentTruncated: a.content_truncated,
          allowEdit: a.allow_edit,
          requestedAt: a.requested_at,
        },
      ]),
    ),
  };
}

interface RunStore extends RunState {
  /** Starts tracking a run of `flowId` (the panel opens). */
  begin: (flowId: string) => void;
  attach: (run: RunInfo) => void;
  /** Shows a past run of `flowId` (from the history) on the canvas and in the panel. */
  showRun: (flowId: string, run: RunInfo) => void;
  apply: (event: RunEvent) => void;
  /** The run couldn't start or the stream was lost: finish with an error (+ details for the log). */
  fail: (message: string, details?: string[]) => void;
  setPanelOpen: (open: boolean) => void;
  reset: () => void;
}

export const useRunStore = create<RunStore>()((set, get) => ({
  ...IDLE_RUN,
  begin: (flowId) =>
    set({ ...IDLE_RUN, flowId, phase: "starting", panelOpen: true, view: get().view + 1 }),
  attach: (run) =>
    set({
      runId: run.run_id,
      phase: run.status,
      createdAt: run.created_at,
      flowVersion: run.flow_version,
    }),
  showRun: (flowId, run) =>
    set(
      fromRunInfo(
        { ...IDLE_RUN, flowId, fromHistory: true, panelOpen: true, view: get().view + 1 },
        run,
      ),
    ),
  apply: (event) => set(applyRunEvent(get(), event)),
  fail: (message, details = []) => {
    const at = new Date().toISOString();
    set({
      phase: "failed",
      error: message,
      errorDetails: details,
      log: [...get().log, ...[message, ...details].map((m) => ({ at, level: "error" as const, message: m }))],
    });
  },
  setPanelOpen: (panelOpen) => set({ panelOpen }),
  reset: () => set({ ...IDLE_RUN, view: get().view + 1 }), // the counter only goes up
}));

/** How a data edge looks during/after a run: carrying data right now, delivered, or skipped. */
export type EdgeRunState = "active" | "delivered" | "skipped" | null;

export function edgeRunState(
  nodes: Record<string, NodeRun>,
  edge: { source: string; target: string; sourceHandle?: string | null },
): EdgeRunState {
  const source = nodes[edge.source];
  if (!source) return null;
  if (source.status === "skipped") return "skipped";
  if (source.status !== "succeeded") return null;
  const handle = edge.sourceHandle ?? "out";
  if (source.handles && !source.handles.includes(handle)) return "skipped";
  return nodes[edge.target]?.status === "running" ? "active" : "delivered";
}

/** A tool attachment: busy while the tool runs, used once it has been called. */
export function toolEdgeRunState(
  nodes: Record<string, NodeRun>,
  edge: { target: string },
): EdgeRunState {
  const tool = nodes[edge.target];
  if (!tool?.calls) return null;
  return tool.status === "running" ? "active" : "delivered";
}
