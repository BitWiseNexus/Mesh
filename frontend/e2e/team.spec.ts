import path from "node:path";

import type { Page } from "@playwright/test";

import { expect, importFixture, test, type Editor } from "./helpers";

const NESTED_FIXTURE = path.join(__dirname, "fixtures", "nested-team-flow.mesh.json");

const panel = (page: Page) => page.getByRole("region", { name: "Run" });
const runStatus = (page: Page) => panel(page).getByRole("status", { name: "Run status" });
/** The run panel's rows: one per step. */
const steps = (page: Page) => panel(page).locator("ol > li");
const nodeStatus = (editor: Editor, node: string, status: string) =>
  editor.node(node).getByRole("img", { name: `Run status: ${status}` });
/** The CEO's call to the Manager, and inside it the Manager's call to the Dev. */
const nestedCalls = (page: Page) => {
  const manager = panel(page)
    .getByRole("listitem", { name: "CEO output" })
    .getByRole("listitem", { name: "Manager output" });
  return { manager, dev: manager.getByRole("listitem", { name: "Dev output" }) };
};

test("a worker's own team shows inside its call, live and from the history", async ({
  editor,
  page,
}) => {
  await editor.open();
  await importFixture(editor, NESTED_FIXTURE, 5);
  await editor.readyToRun();
  await page.getByRole("button", { name: "Run", exact: true }).click();
  await expect(runStatus(page)).toHaveText("Succeeded", { timeout: 15_000 });

  const shown = async () => {
    const { manager, dev } = nestedCalls(page);
    await expect(manager).toContainText("Asked: Ship it");
    await expect(dev).toContainText("Dev: Ship it");
    await expect(steps(page)).toHaveCount(3); // the workers aren't rows of their own
    await expect(panel(page).getByRole("listitem", { name: "Result output" })).toContainText(
      "Dev: Ship it",
    );
  };
  await shown();

  // The run's record keeps the calls: opened from the history, it looks the same.
  await page.getByRole("button", { name: "Run history" }).click();
  await page.getByRole("menuitem", { name: /^Succeeded run/ }).click();
  await expect(panel(page).getByLabel("Run from history")).toContainText("Run from");
  await shown();
});

test("a stopped run stops the workers that were busy", async ({ editor, page }) => {
  await editor.open();
  await importFixture(editor, NESTED_FIXTURE, 5);
  await editor.readyToRun();
  // mock/echo streams a word every 30 ms: ~9 s of work for the Dev.
  const task = Array.from({ length: 300 }, (_, i) => `word${i}`).join(" ");
  await editor.node("Manual Trigger").click();
  await editor.settings.getByRole("textbox", { name: /^Default input/ }).fill(task);
  await page.getByRole("button", { name: "Run", exact: true }).click();

  // The Dev's reply streams into its call while the run is still going.
  const { manager, dev } = nestedCalls(page);
  await expect(dev).toContainText("Dev: word0 word1 word2", { timeout: 15_000 });
  await expect(runStatus(page)).toHaveText("Running…");
  await expect(nodeStatus(editor, "Dev", "Running")).toBeVisible();

  await page.getByRole("button", { name: "Stop" }).click();
  await expect(runStatus(page)).toHaveText("Stopped");
  await expect(dev).toContainText("stopped");
  await expect(manager).toContainText("stopped");
  await expect(dev).toContainText("Dev: word0 word1 word2"); // what it had written stays
  for (const node of ["CEO", "Manager", "Dev"]) {
    await expect(nodeStatus(editor, node, "Stopped")).toBeVisible();
  }
});

test("a Supervisor hands work to its team and combines the answers", async ({ editor, page }) => {
  await editor.open();
  await importFixture(editor, path.join(__dirname, "fixtures", "team-flow.mesh.json"), 5);
  await editor.readyToRun();

  await page.getByRole("button", { name: "Run", exact: true }).click();
  const runPanel = page.getByRole("region", { name: "Run" });
  await expect(runPanel.getByRole("status", { name: "Run status" })).toHaveText("Succeeded", {
    timeout: 15_000,
  });
  const calls = runPanel
    .getByRole("listitem", { name: "Team Lead output" })
    .getByRole("list", { name: "Tool calls" });
  await expect(calls.getByRole("listitem")).toHaveCount(2);
  // Each worker's answer sits inside the Team Lead's call to it, with what it was asked.
  const writer = calls.getByRole("listitem", { name: "Writer output" });
  await expect(writer).toContainText("Asked: Plan the launch");
  await expect(writer).toContainText("Copy for: Plan the launch");
  await expect(calls.getByRole("listitem", { name: "Researcher output" })).toContainText(
    "Facts for: Plan the launch",
  );
  await expect(steps(page)).toHaveCount(3); // the trigger, the Team Lead and the Plan
  const plan = runPanel.getByRole("listitem", { name: "Plan output" });
  await expect(plan).toContainText("Copy for: Plan the launch");
  await expect(plan).toContainText("Facts for: Plan the launch");

  // Without workers, the editor warns.
  await editor.node("Writer").click();
  await page.keyboard.press("Delete");
  await editor.node("Researcher").click();
  await page.keyboard.press("Delete");
  await expect(editor.issuesButton("1 warning")).toBeVisible();
  await editor.issuesButton("1 warning").click();
  await expect(page.getByRole("menu")).toContainText(
    "“Team Lead” has no worker agents — connect agents to its Tools handle",
  );
});
