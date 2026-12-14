"use client";

import { Info, Loader2 } from "lucide-react";
import Link from "next/link";

import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { NODE_HEIGHT, NODE_WIDTH } from "@/lib/flow/graph";
import { plural } from "@/lib/format";
import { useModels } from "@/lib/models-api";
import { CATEGORIES, NODE_REGISTRY } from "@/lib/nodes/registry";
import { TEMPLATES, type FlowTemplate } from "@/templates";
import type { Flow } from "@/types/flow";

/** A small diagram of a flow: its nodes as blocks in their category's colour, and its edges. */
export function FlowThumbnail({ flow, className }: { flow: Flow; className?: string }) {
  const pad = 40;
  const position = new Map(flow.nodes.map((n) => [n.id, n.position]));
  const xs = flow.nodes.map((n) => n.position.x);
  const ys = flow.nodes.map((n) => n.position.y);
  // An edge back to an earlier node (a loop's return) is drawn as an arc over the flow.
  const returns = (edge: Flow["edges"][number]) =>
    edge.type !== "tool_connection" &&
    (position.get(edge.target)?.x ?? 0) <= (position.get(edge.source)?.x ?? 0);
  const arc = 90;
  const arcTop = Math.min(...ys) - arc;
  const left = Math.min(...xs) - pad - (flow.edges.some(returns) ? arc : 0);
  const top = (flow.edges.some(returns) ? arcTop : Math.min(...ys)) - pad;
  const width = Math.max(...xs) + NODE_WIDTH + pad + (flow.edges.some(returns) ? arc : 0) - left;
  const height = Math.max(...ys) + NODE_HEIGHT + pad - top;

  return (
    <svg
      viewBox={`${left} ${top} ${width} ${height}`}
      preserveAspectRatio="xMidYMid meet"
      aria-hidden
      className={className}
    >
      {flow.edges.map((edge) => {
        const from = position.get(edge.source);
        const to = position.get(edge.target);
        if (!from || !to) return null;
        const tool = edge.type === "tool_connection";
        // Data runs from a node's right side to the next one's left; tools hang below their agent.
        const [x1, y1] = tool
          ? [from.x + NODE_WIDTH / 2, from.y + NODE_HEIGHT]
          : [from.x + NODE_WIDTH, from.y + NODE_HEIGHT / 2];
        const [x2, y2] = tool ? [to.x + NODE_WIDTH / 2, to.y] : [to.x, to.y + NODE_HEIGHT / 2];
        const bend = Math.max(60, Math.abs(x2 - x1) / 2);
        const path = tool
          ? `M ${x1} ${y1} L ${x2} ${y2}`
          : returns(edge)
            ? `M ${x1} ${y1} C ${x1 + arc} ${y1}, ${x1 + arc} ${arcTop}, ${x1} ${arcTop} ` +
              `L ${x2} ${arcTop} C ${x2 - arc} ${arcTop}, ${x2 - arc} ${y2}, ${x2} ${y2}`
            : `M ${x1} ${y1} C ${x1 + bend} ${y1}, ${x2 - bend} ${y2}, ${x2} ${y2}`;
        return (
          <path
            key={edge.id}
            d={path}
            fill="none"
            stroke="currentColor"
            strokeWidth={1.25}
            strokeDasharray={tool ? "3 3" : undefined}
            vectorEffect="non-scaling-stroke"
            className="text-muted-foreground/60"
          />
        );
      })}
      {flow.nodes.map((node) => (
        <rect
          key={node.id}
          x={node.position.x}
          y={node.position.y}
          width={NODE_WIDTH}
          height={NODE_HEIGHT}
          rx={16}
          fill={CATEGORIES[NODE_REGISTRY[node.type].category].color}
        />
      ))}
    </svg>
  );
}

function TemplateCard({
  template,
  onUse,
  busy,
  disabled,
}: {
  template: FlowTemplate;
  onUse: () => void;
  busy: boolean;
  disabled: boolean;
}) {
  const { flow, setup } = template;
  return (
    <article aria-label={flow.name} className="flex flex-col rounded-xl border bg-card">
      <div className="rounded-t-xl border-b bg-muted/40 px-3 py-2">
        <FlowThumbnail flow={flow} className="h-20 w-full" />
      </div>
      <div className="flex flex-1 flex-col gap-2 p-3">
        <h3 className="font-medium">{flow.name}</h3>
        <p className="text-sm text-muted-foreground">{flow.description}</p>
        {setup.length > 0 && (
          <ul aria-label="Before it works for real" className="space-y-1 text-xs text-muted-foreground">
            {setup.map((step) => (
              <li key={step} className="flex gap-1.5">
                <Info className="mt-0.5 size-3 shrink-0" />
                {step}
              </li>
            ))}
          </ul>
        )}
        <div className="mt-auto flex items-center justify-between gap-2 pt-1">
          <span className="text-xs text-muted-foreground">{plural(flow.nodes.length, "node")}</span>
          <Button size="sm" onClick={onUse} disabled={disabled}>
            {busy && <Loader2 className="animate-spin" />}
            Use template
          </Button>
        </div>
      </div>
    </article>
  );
}

/** Which model the templates' agents will get, and what that means when it's the test model. */
function ModelNote({ model }: { model: string | null }) {
  if (!model) return null;
  if (model.startsWith("mock/")) {
    return (
      <>
        {" "}
        You have no model API key yet, so agents start with the test model{" "}
        <code className="font-mono text-xs">{model}</code>, which only repeats what it is asked —{" "}
        <Link href="/settings/api-keys" className="font-medium text-foreground underline underline-offset-2">
          add a key
        </Link>{" "}
        for real answers.
      </>
    );
  }
  return (
    <>
      {" "}
      Agents start with your default model, <code className="font-mono text-xs">{model}</code>.
    </>
  );
}

/**
 * The template gallery: open for as long as it's rendered. `onUse` gets the chosen template and
 * the model its agents should use; `using` is the id of the template being created (its button
 * spins, the others wait).
 */
export function TemplateGallery({
  onClose,
  onUse,
  using,
}: {
  onClose: () => void;
  onUse: (template: FlowTemplate, defaultModel: string | null) => void;
  using: string | null;
}) {
  const models = useModels();
  const defaultModel = models.data?.default ?? null;
  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent className="flex max-h-[85dvh] flex-col sm:max-w-4xl">
        <DialogHeader>
          <DialogTitle>Start from a template</DialogTitle>
          <DialogDescription>
            Working flows you can run, take apart and change.
            <ModelNote model={defaultModel} />
          </DialogDescription>
        </DialogHeader>
        <div className="-mx-4 grid min-h-0 gap-3 overflow-y-auto px-4 pb-1 sm:grid-cols-2 lg:grid-cols-3">
          {TEMPLATES.map((template) => (
            <TemplateCard
              key={template.id}
              template={template}
              busy={using === template.id}
              // Until the models have loaded (or failed to), the user's default isn't known.
              disabled={using !== null || models.isPending}
              onUse={() => onUse(template, defaultModel)}
            />
          ))}
        </div>
      </DialogContent>
    </Dialog>
  );
}
