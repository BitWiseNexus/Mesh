/**
 * The template gallery: prebuilt flows to start from (Flows → Templates).
 *
 * A template is a `.mesh.json` file — the format the editor exports — plus an entry in
 * `TEMPLATES` below. To add one: build the flow in the editor, export it, put the file in this
 * folder and list it here. In the file:
 * - leave `model` out of agents: whoever uses the template gets their own default model;
 * - give nodes readable `ref`s and labels — they're what people see in `{{references}}`;
 * - anything that acts on the outside world starts safe: Test mode on, schedules off.
 *
 * `index.test.ts` checks every template against the editor's validation, and
 * `backend/tests/test_templates.py` compiles and runs them with the mock models.
 */
import { parseFlow, withFieldDefaults } from "@/lib/flow/graph";
import { NODE_REGISTRY } from "@/lib/nodes/registry";
import type { Flow } from "@/types/flow";

import aiReplyEndpoint from "./ai-reply-endpoint.mesh.json";
import answerFromDocuments from "./answer-from-documents.mesh.json";
import contentTeam from "./content-team.mesh.json";
import dailyBriefing from "./daily-briefing.mesh.json";
import humanApproval from "./human-approval.mesh.json";
import researchAssistant from "./research-assistant.mesh.json";
import triageAndRoute from "./triage-and-route.mesh.json";
import writeCritiqueImprove from "./write-critique-improve.mesh.json";

export interface FlowTemplate {
  /** Stable id (the file's name). */
  id: string;
  /** The flow as exported; its name and description are the template's. */
  flow: Flow;
  /** What to do before it works for real — shown on the card. Empty: it runs as it is. */
  setup: string[];
}

function template(id: string, raw: unknown, setup: string[] = []): FlowTemplate {
  const parsed = parseFlow(raw);
  if (!parsed.ok) throw new Error(`Template “${id}” is not a valid flow: ${parsed.error}`);
  return { id, flow: parsed.flow, setup };
}

const TEST_MODE = "turn Test mode off";

/** In gallery order: the simplest first. */
export const TEMPLATES: FlowTemplate[] = [
  template("research-assistant", researchAssistant),
  template("content-team", contentTeam),
  template("write-critique-improve", writeCritiqueImprove),
  template("triage-and-route", triageAndRoute, [
    `To post to Slack: add a bot token and ${TEST_MODE}`,
  ]),
  template("human-approval", humanApproval, [`To send the email: add a Resend key and ${TEST_MODE}`]),
  template("answer-from-documents", answerFromDocuments, [
    "Choose a knowledge base in “Find passages”",
  ]),
  template("ai-reply-endpoint", aiReplyEndpoint, ["Call the URL shown on the Webhook trigger"]),
  template("daily-briefing", dailyBriefing, [
    "Turn the schedule on when you're ready",
    `To send the email: add a Resend key and ${TEST_MODE}`,
  ]),
];

/**
 * A new flow from `template`: every field has a value, and agents use `defaultModel` (what new
 * agents get for this user; null = the catalog's default).
 */
export function instantiateTemplate(template: FlowTemplate, defaultModel: string | null): Flow {
  const flow = structuredClone(template.flow);
  return {
    ...flow,
    flow_id: null,
    nodes: flow.nodes.map((node) => {
      const data = { ...withFieldDefaults(node.type, node.data) };
      for (const field of NODE_REGISTRY[node.type].fields) {
        if (field.kind === "model" && defaultModel && !(field.key in node.data)) {
          data[field.key] = defaultModel;
        }
      }
      return { ...node, data };
    }),
  };
}
