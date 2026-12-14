import { readdirSync } from "node:fs";

import { describe, expect, it } from "vitest";

import { fromFlow, NODE_HEIGHT, NODE_WIDTH } from "@/lib/flow/graph";
import { REF_PATTERN } from "@/lib/flow/refs";
import { validateFlow } from "@/lib/flow/validate";
import { NODE_REGISTRY } from "@/lib/nodes/registry";
import { MAX_FLOW_DESCRIPTION_LENGTH, MAX_FLOW_NAME_LENGTH } from "@/types/flow";

import { instantiateTemplate, TEMPLATES } from "./index";

/** What a template may still need from its user when it's opened: nothing, except here. */
const EXPECTED_ISSUES: Record<string, string[]> = {
  "answer-from-documents": ["required:node_retriever:knowledge_base_id"],
};

const isAgent = (type: string) => type === "agent_node" || type === "agent_supervisor";

describe("the gallery", () => {
  it("lists every template file in this folder", () => {
    const files = readdirSync(__dirname)
      .filter((name) => name.endsWith(".mesh.json"))
      .map((name) => name.replace(".mesh.json", ""));
    expect(TEMPLATES.map((t) => t.id).sort()).toEqual(files.sort());
  });

  it("lists each template once, with a name and a description", () => {
    expect(TEMPLATES.length).toBeGreaterThanOrEqual(6);
    expect(new Set(TEMPLATES.map((t) => t.id)).size).toBe(TEMPLATES.length);
    expect(new Set(TEMPLATES.map((t) => t.flow.name)).size).toBe(TEMPLATES.length);
    for (const { id, flow } of TEMPLATES) {
      expect(id).toMatch(/^[a-z][a-z0-9-]*$/);
      expect(flow.name.length).toBeLessThanOrEqual(MAX_FLOW_NAME_LENGTH);
      expect(flow.name).not.toBe("Imported flow"); // the import fallback: the file has no name
      expect(flow.description.length).toBeGreaterThan(20);
      expect(flow.description.length).toBeLessThanOrEqual(MAX_FLOW_DESCRIPTION_LENGTH);
    }
  });
});

describe.each(TEMPLATES)("template $id", (template) => {
  const flow = instantiateTemplate(template, "some-model");
  const canvas = fromFlow(flow);

  it("is valid in the editor as soon as it's opened", () => {
    const issues = validateFlow(canvas.nodes, canvas.edges);
    expect(issues.map((i) => i.id)).toEqual(EXPECTED_ISSUES[template.id] ?? []);
  });

  it("leaves the model to whoever uses it", () => {
    const agents = template.flow.nodes.filter((n) => isAgent(n.type));
    expect(agents.filter((n) => "model" in n.data)).toEqual([]);
    for (const node of flow.nodes.filter((n) => isAgent(n.type))) {
      expect(node.data.model).toBe("some-model");
    }
    // Without a suggestion (the models couldn't be loaded): the catalog's default.
    for (const node of instantiateTemplate(template, null).nodes.filter((n) => isAgent(n.type))) {
      expect(node.data.model).toBe(NODE_REGISTRY[node.type].defaultData.model);
    }
  });

  it("becomes a complete, new flow without changing the template", () => {
    const before = JSON.stringify(template.flow);
    const created = instantiateTemplate(template, "some-model");
    expect(created.flow_id).toBeNull();
    for (const node of created.nodes) {
      for (const field of NODE_REGISTRY[node.type].fields) expect(node.data).toHaveProperty(field.key);
    }
    created.nodes[0].data.label = "changed";
    expect(JSON.stringify(template.flow)).toBe(before);
  });

  it("has readable, unique refs that loading doesn't have to repair", () => {
    const refs = template.flow.nodes.map((n) => n.ref);
    for (const ref of refs) expect(ref).toMatch(REF_PATTERN);
    expect(canvas.nodes.map((n) => n.ref)).toEqual(refs);
    expect(refs.filter((r) => /^node_|_\d+$/.test(r ?? ""))).toEqual([]); // no generated names
  });

  it("starts safe: nothing is sent, scheduled or tied to someone's account", () => {
    for (const node of flow.nodes) {
      const fields = NODE_REGISTRY[node.type].fields;
      if (fields.some((f) => f.key === "test_mode")) expect(node.data.test_mode).toBe(true);
      if (node.type === "trigger_cron") expect(node.data.enabled).toBe(false);
      for (const field of fields.filter((f) => f.kind === "credential")) {
        expect(node.data[field.key] || null).toBeNull();
      }
      if (node.type === "trigger_webhook") expect(node.data.secret).toBe("");
    }
  });

  it("uses only node types that can run, laid out without overlaps", () => {
    for (const node of flow.nodes) {
      expect(NODE_REGISTRY[node.type].comingSoon ?? false).toBe(false);
    }
    const overlapping = flow.nodes.flatMap((a, i) =>
      flow.nodes
        .slice(i + 1)
        .filter(
          (b) =>
            Math.abs(a.position.x - b.position.x) < NODE_WIDTH &&
            Math.abs(a.position.y - b.position.y) < NODE_HEIGHT,
        )
        .map((b) => `${a.id} / ${b.id}`),
    );
    expect(overlapping).toEqual([]);
  });
});
