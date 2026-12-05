/**
 * Runs API (see backend/app/api/runs.py) and its live event stream. Event shapes mirror
 * backend/app/engine/events.py.
 */
import type { ApiClient } from "@/lib/api";
import { createSseParser } from "@/lib/sse";

export type RunStatus = "queued" | "running" | "paused" | "succeeded" | "failed" | "cancelled";
export type NodeRunStatus =
  | "pending"
  | "running"
  | "waiting"
  | "succeeded"
  | "failed"
  | "skipped"
  | "cancelled";

/** An Approval Gate waiting for a reviewer. */
export interface PendingApproval {
  node_id: string;
  message: string;
  /** What reached the gate (a text preview when `content_truncated`). */
  content: unknown;
  content_truncated: boolean;
  /** The reviewer may change the content before approving. */
  allow_edit: boolean;
  requested_at: string;
}

/** An approval waiting for the user, in any of their flows (`GET /approvals`). */
export interface PendingApprovalItem {
  run_id: string;
  flow_id: string;
  flow_name: string;
  node_id: string;
  message: string;
  requested_at: string;
}

export interface NodeRunState {
  status: NodeRunStatus;
  started_at: string | null;
  finished_at: string | null;
  output: unknown;
  output_truncated: boolean;
  error: string | null;
  handles: string[] | null;
  /** Tools: how often the agent called it (the other fields describe the latest call). */
  calls?: number | null;
  /** Steps inside a loop: the pass this entry is from (the latest one). */
  iteration?: number | null;
}

/** One tool call an agent made during a run, as stored. */
export interface ToolCallRecord {
  call_id: string;
  /** The agent that made the call. */
  node_id: string;
  /** The node that ran as the tool ("" if the model named a tool that doesn't exist). */
  tool_node_id: string;
  /** The call this one was made inside (its agent was working as a tool itself). */
  parent_call_id: string | null;
  name: string;
  /** A text preview when `arguments_truncated`. */
  arguments: unknown;
  arguments_truncated: boolean;
  /** `cancelled`: the run ended while the tool was still working. */
  status: "running" | "succeeded" | "failed" | "cancelled";
  /** A text preview when `output_truncated`. */
  output: unknown;
  output_truncated: boolean;
  error: string | null;
  started_at: string;
  finished_at: string | null;
}

/** A run in a flow's history (no node states). */
export interface RunSummary {
  run_id: string;
  flow_version: number;
  status: RunStatus;
  trigger_id: string;
  error: string | null;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
}

export interface RunInfo {
  run_id: string;
  flow_id: string;
  flow_name?: string;
  flow_version: number;
  status: RunStatus;
  trigger_id: string;
  input: string | null;
  error: string | null;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  node_states: Record<string, NodeRunState>;
  /** Status `paused`: the gates waiting for a reviewer. */
  pending_approvals?: PendingApproval[];
  /** The tool calls the run's agents made, oldest first (of a looped step: its latest pass). */
  tool_calls?: ToolCallRecord[];
  /** There were more calls than are kept. */
  tool_calls_truncated?: boolean;
}

interface Stamped {
  at: string;
  seq: number;
}

export type RunEvent =
  | (Stamped & { type: "run_started"; run_id: string; trigger_id: string })
  | (Stamped & {
      type: "node_started";
      node_id: string;
      /** Inside a loop: which pass of the innermost loop (1, 2, …). */
      iteration?: number;
    })
  | (Stamped & {
      type: "token";
      node_id: string;
      text: string;
      /** Set when the node is working as a tool: the call it's answering. */
      call_id?: string;
    })
  | (Stamped & {
      type: "log";
      node_id?: string;
      level: "info" | "warning" | "error";
      message: string;
      call_id?: string;
    })
  | (Stamped & {
      type: "tool_call";
      /** The calling agent. */
      node_id: string;
      /** The node attached as the tool ("" if the model named a tool that doesn't exist). */
      tool_node_id: string;
      /** Unique in the run. */
      call_id: string;
      /** The call the agent itself is answering, when it's working as a tool (a worker). */
      parent_call_id?: string;
      name: string;
      arguments: unknown;
    })
  | (Stamped & {
      type: "tool_result";
      node_id: string;
      tool_node_id: string;
      call_id: string;
      status: "succeeded" | "failed";
      output?: unknown;
      error?: string;
    })
  | (Stamped & {
      type: "node_finished";
      node_id: string;
      status: Exclude<NodeRunStatus, "pending" | "running">;
      output?: unknown;
      handles?: string[];
      error?: string;
    })
  | (Stamped & { type: "run_finished"; status: Exclude<RunStatus, "queued" | "running">; error?: string })
  | (Stamped & {
      type: "approval_requested";
      node_id: string;
      message: string;
      content: unknown;
      allow_edit: boolean;
    })
  | (Stamped & { type: "approval_decided"; node_id: string; approved: boolean; edited: boolean })
  /** Nothing else can run until someone answers the pending approvals. Ends the stream. */
  | (Stamped & { type: "run_paused"; pending: string[] })
  | (Stamped & { type: "run_resumed" })
  /** Sent instead of events when the run is no longer live on the server. */
  | { type: "snapshot"; run: RunInfo };

export interface RunRequest {
  trigger_id?: string;
  input?: string;
}

export function runsApi(api: ApiClient) {
  const path = (id: string) => `/runs/${encodeURIComponent(id)}`;
  return {
    start: (flowId: string, body: RunRequest = {}) =>
      api.post<RunInfo>(`/flows/${encodeURIComponent(flowId)}/runs`, body),
    get: (runId: string) => api.get<RunInfo>(path(runId)),
    /** The flow's latest runs, newest first. */
    list: (flowId: string, limit = 25) =>
      api.get<RunSummary[]>(`/flows/${encodeURIComponent(flowId)}/runs?limit=${limit}`),
    cancel: (runId: string) => api.post<RunInfo>(`${path(runId)}/cancel`),
    /** Answers a waiting Approval Gate; the run continues (follow its stream). Pass `content`
     *  only to continue with an edited version. */
    answer: (runId: string, nodeId: string, body: { approved: boolean; content?: unknown }) =>
      api.post<RunInfo>(`${path(runId)}/approvals/${encodeURIComponent(nodeId)}`, body),
    /** Everything waiting for the user's approval, oldest first. */
    approvals: () => api.get<PendingApprovalItem[]>("/approvals"),
    /** One connection to the run's event stream; resolves when the server ends it. */
    async stream(
      runId: string,
      onEvent: (event: RunEvent) => void,
      { after = 0, signal }: { after?: number; signal?: AbortSignal } = {},
    ): Promise<void> {
      const response = await api.fetch(`${path(runId)}/stream`, {
        headers: after > 0 ? { "Last-Event-ID": String(after) } : {},
        signal,
      });
      if (!response.body) throw new Error("This browser can't read streamed responses.");
      const parser = createSseParser((message) => onEvent(JSON.parse(message.data) as RunEvent));
      const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
      for (;;) {
        const { done, value } = await reader.read();
        if (done) return;
        parser.feed(value);
      }
    },
  };
}

export const runKeys = {
  list: (flowId: string) => ["runs", flowId] as const,
  approvals: ["approvals"] as const,
};

const isFinished = (event: RunEvent) =>
  event.type === "run_finished" || event.type === "run_paused" || event.type === "snapshot";

/**
 * Follows a run until it finishes, reconnecting (with Last-Event-ID, so nothing is lost or
 * repeated) when the connection drops. Gives up after `attempts` failed connections in a row.
 */
export async function followRun(
  api: ReturnType<typeof runsApi>,
  runId: string,
  onEvent: (event: RunEvent) => void,
  { signal, attempts = 5 }: { signal?: AbortSignal; attempts?: number } = {},
): Promise<void> {
  let lastSeq = 0;
  let failures = 0;
  let finished = false;
  const handle = (event: RunEvent) => {
    if ("seq" in event) {
      if (event.seq <= lastSeq) return;
      lastSeq = event.seq;
    }
    failures = 0;
    if (isFinished(event)) finished = true;
    onEvent(event);
  };
  while (!finished && !signal?.aborted) {
    let failure: unknown = null;
    try {
      await api.stream(runId, handle, { after: lastSeq, signal });
    } catch (error) {
      failure = error;
    }
    if (finished || signal?.aborted) return;
    // Ended (or broke) before the run finished. Events reset `failures`, so only connections in
    // a row that get nothing count towards giving up.
    if (++failures >= attempts) throw failure ?? new Error("Lost the connection to the run.");
    await sleep(Math.min(500 * 2 ** failures, 5000), signal);
  }
}

function sleep(ms: number, signal?: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    const timer = setTimeout(resolve, ms);
    signal?.addEventListener("abort", () => {
      clearTimeout(timer);
      resolve();
    });
  });
}
