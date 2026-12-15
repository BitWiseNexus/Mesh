import { beforeEach, describe, expect, it } from "vitest";

import type { RunEvent, RunInfo } from "@/lib/runs-api";

import {
  applyRunEvent,
  edgeRunState,
  fromRunInfo,
  IDLE_RUN,
  isRunActive,
  toolEdgeRunState,
  useRunStore,
  type RunState,
} from "./run-store";

const at = "2026-01-01T00:00:00.000Z";
let seq = 0;
const e = (event: Record<string, unknown>) => ({ at, seq: ++seq, ...event }) as RunEvent;

const replay = (...events: RunEvent[]): RunState =>
  events.reduce(applyRunEvent, { ...IDLE_RUN, phase: "queued" } as RunState);

describe("applyRunEvent", () => {
  it("builds node statuses, streamed text, outputs and a log", () => {
    const state = replay(
      e({ type: "run_started", run_id: "r", trigger_id: "t" }),
      e({ type: "node_started", node_id: "t" }),
      e({ type: "node_finished", node_id: "t", status: "succeeded", output: "hi", handles: ["out"] }),
      e({ type: "node_started", node_id: "a" }),
      e({ type: "token", node_id: "a", text: "Hel" }),
      e({ type: "token", node_id: "a", text: "lo" }),
      e({ type: "log", node_id: "a", level: "warning", message: "{{x.output}} has no value" }),
    );
    expect(state.phase).toBe("running");
    expect(state.order).toEqual(["t", "a"]);
    expect(state.nodes.t).toMatchObject({ status: "succeeded", output: "hi", handles: ["out"] });
    expect(state.nodes.a).toMatchObject({ status: "running", text: "Hello" });
    expect(state.log.map((l) => [l.level, l.nodeId, l.message])).toEqual([
      ["info", undefined, "Run started"],
      ["info", "t", "started"],
      ["info", "t", "finished"],
      ["info", "a", "started"],
      ["warning", "a", "{{x.output}} has no value"],
    ]);
  });

  it("records failures and the run's outcome", () => {
    const state = replay(
      e({ type: "run_started", run_id: "r", trigger_id: "t" }),
      e({ type: "node_started", node_id: "a" }),
      e({ type: "node_finished", node_id: "a", status: "failed", error: "No API key" }),
      e({ type: "run_finished", status: "failed", error: "“Agent” failed: No API key" }),
    );
    expect(state.phase).toBe("failed");
    expect(state.error).toBe("“Agent” failed: No API key");
    expect(state.nodes.a).toMatchObject({ status: "failed", error: "No API key" });
    expect(state.log.at(-2)).toMatchObject({ level: "error", message: "failed: No API key" });
    expect(state.finishedAt).toBe(at);
    expect(isRunActive(state.phase)).toBe(false);
  });

  it("replaces everything with a snapshot", () => {
    const run: RunInfo = {
      run_id: "r",
      flow_id: "f",
      flow_version: 2,
      status: "succeeded",
      trigger_id: "t",
      input: null,
      error: null,
      created_at: at,
      started_at: at,
      finished_at: "2026-01-01T00:00:02.000Z",
      node_states: {
        a: {
          status: "succeeded",
          started_at: "2026-01-01T00:00:01.000Z",
          finished_at: at,
          output: "reply",
          output_truncated: false,
          error: null,
          handles: ["out"],
        },
        t: {
          status: "succeeded",
          started_at: at,
          finished_at: at,
          output: { x: 1 },
          output_truncated: false,
          error: null,
          handles: ["out"],
        },
      },
    };
    const before = replay(e({ type: "node_started", node_id: "zzz" }));
    const state = applyRunEvent(before, { type: "snapshot", run });
    expect(state).toEqual(fromRunInfo(before, run));
    expect(state.order).toEqual(["t", "a"]); // by start time
    expect(state.nodes.a.text).toBe("reply");
    expect(state.nodes.zzz).toBeUndefined();
    expect(state.phase).toBe("succeeded");
  });
});

describe("tool calls", () => {
  const call = (id: string, tool: string) =>
    e({ type: "tool_call", node_id: "a", tool_node_id: tool, call_id: id, name: `fn_${tool}`, arguments: { q: "x" } });

  it("track the calls and the tool node's latest status", () => {
    const running = replay(e({ type: "node_started", node_id: "a" }), call("c1", "s"));
    expect(running.nodes.s).toMatchObject({ status: "running", calls: 1 });
    expect(running.calls).toEqual({
      c1: {
        callId: "c1",
        nodeId: "a",
        toolNodeId: "s",
        name: "fn_s",
        arguments: { q: "x" },
        status: "running",
        text: "",
        startedAt: at,
      },
    });
    expect(running.callOrder).toEqual(["c1"]);
    expect(running.order).toEqual(["a"]); // tools aren't steps: they show inside their agent
    expect(toolEdgeRunState(running.nodes, { target: "s" })).toBe("active");

    const done = [
      e({ type: "tool_result", node_id: "a", tool_node_id: "s", call_id: "c1", status: "failed", error: "down" }),
      call("c2", "s"),
      e({ type: "tool_result", node_id: "a", tool_node_id: "s", call_id: "c2", status: "succeeded", output: [1] }),
    ].reduce(applyRunEvent, running);
    expect(done.nodes.s).toMatchObject({ status: "succeeded", calls: 2, output: [1], error: undefined });
    expect(done.callOrder.map((id) => done.calls[id]).map((c) => [c.status, c.error ?? c.output])).toEqual([
      ["failed", "down"],
      ["succeeded", [1]],
    ]);
    expect(done.calls.c2.finishedAt).toBe(at);
    expect(done.log.map((l) => [l.level, l.message]).slice(-3)).toEqual([
      ["warning", "fn_s failed: down"],
      ["info", "calls fn_s"],
      ["info", "fn_s returned"],
    ]);
    expect(toolEdgeRunState(done.nodes, { target: "s" })).toBe("delivered");
    expect(toolEdgeRunState(done.nodes, { target: "never_called" })).toBeNull();
  });

  it("a call to a tool that doesn't exist is a call without a tool node", () => {
    const state = replay(call("c1", ""));
    expect(state.nodes).toEqual({});
    expect(state.calls.c1).toMatchObject({ nodeId: "a", toolNodeId: "", status: "running" });
  });

  describe("of workers", () => {
    // lead (a step) asks worker w twice at once; w uses its own tool s while answering c1.
    const ask = (id: string) =>
      e({ type: "tool_call", node_id: "lead", tool_node_id: "w", call_id: id, name: "w", arguments: { input: id } });
    const team = () =>
      replay(
        e({ type: "node_started", node_id: "lead" }),
        e({ type: "token", node_id: "lead", text: "Let me ask. " }),
        ask("c1"),
        ask("c2"),
        e({ type: "token", node_id: "w", call_id: "c1", text: "one " }),
        e({ type: "token", node_id: "w", call_id: "c2", text: "uno " }),
        e({ type: "tool_call", node_id: "w", tool_node_id: "s", call_id: "c3", parent_call_id: "c1", name: "s", arguments: {} }),
        e({ type: "tool_result", node_id: "w", tool_node_id: "s", call_id: "c3", status: "succeeded", output: "found" }),
        e({ type: "token", node_id: "w", call_id: "c1", text: "two" }),
        e({ type: "token", node_id: "w", call_id: "c2", text: "dos" }),
      );

    it("keep each call's streamed text apart, and out of the step's", () => {
      const state = team();
      expect(state.calls.c1.text).toBe("one two");
      expect(state.calls.c2.text).toBe("uno dos");
      expect(state.nodes.lead.text).toBe("Let me ask. ");
      expect(state.nodes.w.text).toBe(""); // the worker node only carries a status for the canvas
      expect(state.order).toEqual(["lead"]);
    });

    it("form a tree", () => {
      const state = team();
      expect(state.callOrder).toEqual(["c1", "c2", "c3"]);
      expect(state.callOrder.map((id) => state.calls[id].parentCallId)).toEqual([undefined, undefined, "c1"]);
      expect(state.calls.c3).toMatchObject({ nodeId: "w", toolNodeId: "s", status: "succeeded", output: "found" });
    });

    it("text for a call that was never announced is dropped", () => {
      const state = replay(e({ type: "token", node_id: "w", call_id: "nope", text: "lost" }));
      expect(state.nodes).toEqual({});
      expect(state.calls).toEqual({});
    });

    it("are stopped when the run ends under them", () => {
      const state = applyRunEvent(team(), e({ type: "run_finished", status: "cancelled" }));
      expect(state.callOrder.map((id) => state.calls[id].status)).toEqual(["cancelled", "cancelled", "succeeded"]);
      expect(state.calls.c1.finishedAt).toBe(at);
      expect(state.nodes.w.status).toBe("cancelled"); // no spinner left on the canvas
      expect(state.nodes.s.status).toBe("succeeded");
    });

    it("a step that runs again (a loop) starts with no calls", () => {
      const other = e({ type: "tool_call", node_id: "b", tool_node_id: "s", call_id: "c9", name: "s", arguments: {} });
      const again = [other, e({ type: "node_started", node_id: "lead", iteration: 2 })].reduce(applyRunEvent, team());
      expect(again.callOrder).toEqual(["c9"]); // lead's calls and what was made inside them
      expect(Object.keys(again.calls)).toEqual(["c9"]);
      expect(again.nodes.w.calls).toBe(2); // the tool's badge still counts every call
    });
  });

  describe("from a stored run", () => {
    const later = "2026-01-01T00:00:05.000Z";
    const state = (status: "running" | "succeeded" | "failed" | "cancelled", output: unknown = "done") => ({
      status,
      started_at: later,
      finished_at: status === "running" ? null : later,
      output: status === "succeeded" ? output : null,
      output_truncated: false,
      error: null,
      handles: null,
    });
    const record = (id: string, node: string, tool: string, extra: Record<string, unknown> = {}) => ({
      call_id: id,
      node_id: node,
      tool_node_id: tool,
      parent_call_id: null,
      name: tool,
      arguments: { input: "x" },
      arguments_truncated: false,
      status: "succeeded" as const,
      output: "answer",
      output_truncated: false,
      error: null,
      started_at: later,
      finished_at: later,
      ...extra,
    });
    const run = (extra: Partial<RunInfo>): RunInfo => ({
      run_id: "r",
      flow_id: "f",
      flow_version: 1,
      status: "succeeded",
      trigger_id: "t",
      input: null,
      error: null,
      created_at: at,
      started_at: at,
      finished_at: later,
      node_states: { lead: state("succeeded"), w: { ...state("succeeded"), calls: 1 } },
      ...extra,
    });

    it("rebuild the tree; tools aren't rows of their own", () => {
      const shown = fromRunInfo(
        IDLE_RUN,
        run({
          tool_calls: [
            record("c1", "lead", "w", { output_truncated: true }),
            record("c2", "w", "s", { parent_call_id: "c1", status: "failed", output: null, error: "down" }),
          ],
          tool_calls_truncated: true,
        }),
      );
      expect(shown.order).toEqual(["lead"]);
      expect(shown.callOrder).toEqual(["c1", "c2"]);
      expect(shown.calls.c1).toMatchObject({
        nodeId: "lead",
        toolNodeId: "w",
        status: "succeeded",
        text: "answer", // a worker's reply is its output
        outputTruncated: true,
        startedAt: later,
      });
      expect(shown.calls.c2).toMatchObject({ parentCallId: "c1", status: "failed", error: "down" });
      expect(shown.callsTruncated).toBe(true);
      expect(shown.nodes.w).toMatchObject({ status: "succeeded", calls: 1 }); // still there for the canvas
    });

    it("leave out calls of a step's earlier pass and whatever hangs from them", () => {
      const shown = fromRunInfo(
        IDLE_RUN,
        run({
          tool_calls: [
            record("old", "lead", "w", { started_at: at }),
            record("old_inner", "w", "s", { parent_call_id: "old", started_at: at }),
            record("orphan", "w", "s", { parent_call_id: "never_stored" }),
            record("new", "lead", "w"),
          ],
        }),
      );
      expect(shown.callOrder).toEqual(["new"]);
    });

    it("show nothing as running once the run has ended", () => {
      const interrupted = run({
        status: "failed",
        node_states: { lead: state("running"), w: { ...state("running"), calls: 1 } },
        tool_calls: [record("c1", "lead", "w", { status: "running", output: null, finished_at: null })],
      });
      const shown = fromRunInfo(IDLE_RUN, interrupted);
      expect(shown.calls.c1).toMatchObject({ status: "cancelled", finishedAt: later });
      expect(shown.nodes.lead.status).toBe("cancelled");
      expect(shown.nodes.w.status).toBe("cancelled");
      // A run that is still going keeps its spinners.
      const live = fromRunInfo(IDLE_RUN, { ...interrupted, status: "running", finished_at: null });
      expect(live.calls.c1.status).toBe("running");
      expect(live.nodes.lead.status).toBe("running");
    });

    it("runs stored before calls were kept still list their tools as rows", () => {
      const shown = fromRunInfo(IDLE_RUN, run({}));
      expect(shown.order).toEqual(["lead", "w"]);
      expect(shown.calls).toEqual({});
      expect(shown.callsTruncated).toBe(false);
    });
  });
});

describe("edgeRunState", () => {
  const { nodes } = replay(
    e({ type: "node_finished", node_id: "if", status: "succeeded", output: 1, handles: ["true"] }),
    e({ type: "node_started", node_id: "yes" }),
    e({ type: "node_finished", node_id: "skip", status: "skipped" }),
  );

  it.each([
    [{ source: "if", target: "yes", sourceHandle: "true" }, "active"],
    [{ source: "if", target: "no", sourceHandle: "false" }, "skipped"],
    [{ source: "if", target: "done", sourceHandle: "true" }, "delivered"],
    [{ source: "skip", target: "x" }, "skipped"],
    [{ source: "yes", target: "x" }, null],
    [{ source: "unknown", target: "x" }, null],
  ])("%o → %s", (edge, expected) => {
    expect(edgeRunState(nodes, edge)).toBe(expected);
  });
});

describe("approvals", () => {
  it("pause on a waiting gate and resume once it's answered", () => {
    const paused = replay(
      e({ type: "run_started", run_id: "r", trigger_id: "t" }),
      e({ type: "approval_requested", node_id: "gate", message: "Publish?", content: "draft", allow_edit: true }),
      e({ type: "run_paused", pending: ["gate"] }),
    );
    expect(paused.phase).toBe("paused");
    expect(isRunActive(paused.phase)).toBe(false); // other runs can start meanwhile
    expect(paused.nodes.gate.status).toBe("waiting");
    expect(paused.approvals).toEqual({
      gate: { message: "Publish?", content: "draft", contentTruncated: false, allowEdit: true, requestedAt: at },
    });

    const resumed = [
      e({ type: "run_resumed" }),
      e({ type: "approval_decided", node_id: "gate", approved: true, edited: true }),
      e({ type: "node_finished", node_id: "gate", status: "succeeded", output: "final", handles: ["approved"] }),
    ].reduce(applyRunEvent, paused);
    expect(resumed.phase).toBe("running");
    expect(resumed.approvals).toEqual({});
    expect(resumed.nodes.gate).toMatchObject({ status: "succeeded", output: "final" });
    expect(resumed.log.map((l) => l.message).slice(-4)).toEqual([
      "Waiting for approval",
      "Run resumed",
      "approved by the reviewer (edited)",
      "finished",
    ]);
  });

  it("restores waiting gates from a paused run's record", () => {
    const run = {
      run_id: "r",
      flow_id: "f",
      flow_version: 1,
      status: "paused",
      trigger_id: "t",
      input: null,
      error: null,
      created_at: at,
      started_at: at,
      finished_at: null,
      node_states: {},
      pending_approvals: [
        {
          node_id: "gate",
          message: "Check it",
          content: { a: 1 },
          content_truncated: true,
          allow_edit: true,
          requested_at: at,
        },
      ],
    } satisfies RunInfo;
    const state = fromRunInfo(IDLE_RUN, run);
    expect(state.phase).toBe("paused");
    expect(state.approvals.gate).toEqual({
      message: "Check it",
      content: { a: 1 },
      contentTruncated: true,
      allowEdit: true,
      requestedAt: at,
    });
  });
});

describe("loops", () => {
  it("records which pass a node is on", () => {
    const state = replay(
      e({ type: "node_started", node_id: "a", iteration: 1 }),
      e({ type: "node_finished", node_id: "a", status: "succeeded", output: "x!", handles: ["out"] }),
      e({ type: "node_started", node_id: "a", iteration: 2 }),
    );
    expect(state.nodes.a).toMatchObject({ status: "running", iteration: 2, text: "" });
    expect(state.order).toEqual(["a"]);
  });
});

describe("useRunStore", () => {
  beforeEach(() => useRunStore.getState().reset());

  it("shows a past run from the history", () => {
    const run: RunInfo = {
      run_id: "old",
      flow_id: "f1",
      flow_version: 3,
      status: "succeeded",
      trigger_id: "t",
      input: null,
      error: null,
      created_at: at,
      started_at: at,
      finished_at: at,
      node_states: {
        a: {
          status: "succeeded",
          started_at: at,
          finished_at: at,
          output: "done",
          output_truncated: false,
          error: null,
          handles: ["out"],
          iteration: 4,
        },
      },
    };
    useRunStore.getState().showRun("f1", run);
    expect(useRunStore.getState()).toMatchObject({
      flowId: "f1",
      runId: "old",
      phase: "succeeded",
      fromHistory: true,
      panelOpen: true,
      createdAt: at,
      flowVersion: 3,
    });
    expect(useRunStore.getState().nodes.a).toMatchObject({ output: "done", iteration: 4 });
    // Starting a new run is a live one again.
    useRunStore.getState().begin("f1");
    expect(useRunStore.getState()).toMatchObject({ fromHistory: false, nodes: {}, flowVersion: null });
  });

  it("remembers when a started run was created, and from which version", () => {
    useRunStore.getState().begin("f1");
    useRunStore.getState().attach({ run_id: "r", status: "queued", created_at: at, flow_version: 7 } as RunInfo);
    expect(useRunStore.getState()).toMatchObject({ runId: "r", createdAt: at, flowVersion: 7 });
  });

  it("begins a run with the panel open and fails with details in the log", () => {
    const store = useRunStore.getState();
    store.begin("f1");
    expect(useRunStore.getState()).toMatchObject({ flowId: "f1", phase: "starting", panelOpen: true });
    store.fail("Some nodes can't run yet.", ["“If / Else”: can't run yet"]);
    const state = useRunStore.getState();
    expect(state.phase).toBe("failed");
    expect(state.error).toBe("Some nodes can't run yet.");
    expect(state.errorDetails).toEqual(["“If / Else”: can't run yet"]); // shown under it
    expect(state.log.map((l) => l.message)).toEqual([
      "Some nodes can't run yet.",
      "“If / Else”: can't run yet",
    ]);
  });
});
