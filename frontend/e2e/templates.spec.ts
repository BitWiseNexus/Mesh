import type { Page } from "@playwright/test";

import { expect, openDashboard, test } from "./helpers";

const gallery = (page: Page) => page.getByRole("dialog", { name: "Start from a template" });
const useTemplate = (page: Page, name: string) =>
  gallery(page).getByRole("article", { name, exact: true }).getByRole("button", { name: "Use template" });

test("a template from the gallery becomes a flow that runs", async ({ editor, page }) => {
  await openDashboard(page);
  // A new account has no flows: the empty dashboard offers the gallery.
  await page.getByRole("button", { name: "Browse templates" }).click();
  await expect(gallery(page).getByRole("article")).toHaveCount(8);
  // No API key here, so agents get the test model — and the gallery says what that means.
  await expect(gallery(page)).toContainText("agents start with the test model mock/echo");
  await expect(gallery(page).getByRole("link", { name: "add a key" })).toHaveAttribute(
    "href",
    "/settings/api-keys",
  );
  const triage = gallery(page).getByRole("article", { name: "Triage and route" });
  await expect(triage).toContainText("5 nodes");
  await expect(triage).toContainText("To post to Slack: add a bot token and turn Test mode off");

  await useTemplate(page, "Triage and route").click();
  await page.waitForURL(/\/flows\/[A-Za-z0-9]+$/);
  await expect(page.getByText("Created “Triage and route” from the template")).toBeVisible();
  await expect(editor.nodes).toHaveCount(5);
  await expect(editor.toolbar.getByLabel("Flow name")).toHaveValue("Triage and route");
  await editor.readyToRun(); // saved, and nothing to fix
  await editor.node("Classifier").click();
  await expect(editor.settings.getByRole("combobox", { name: /^Model/ })).toHaveValue("mock/echo");

  // It runs as it is. The test model repeats the request instead of answering "URGENT", so
  // the request goes to the backlog and nobody is alerted.
  await page.getByRole("button", { name: "Run", exact: true }).click();
  const runPanel = page.getByRole("region", { name: "Run" });
  await expect(runPanel.getByRole("status", { name: "Run status" })).toHaveText("Succeeded", {
    timeout: 15_000,
  });
  await expect(runPanel.getByRole("listitem", { name: "Add to backlog output" })).toContainText(
    "customers can't pay",
  );
  await expect(
    editor.node("Alert the team").getByRole("img", { name: "Run status: Skipped" }),
  ).toBeVisible();

  // The flow is in the list, and the gallery is also reachable from there.
  await page.getByRole("link", { name: "Flows", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Flows", exact: true })).toBeVisible();
  await expect(gallery(page)).toHaveCount(0); // it closed for good when the flow was created
  await expect(page.getByRole("article", { name: "Triage and route" })).toContainText("5 nodes");
  await page.getByRole("button", { name: "Templates" }).click();
  // This one needs a knowledge base: the card says so, and the editor points at the field.
  await expect(
    gallery(page).getByRole("article", { name: "Answer from your documents" }),
  ).toContainText("Choose a knowledge base in “Find passages”");
  await useTemplate(page, "Answer from your documents").click();
  await page.waitForURL(/\/flows\/[A-Za-z0-9]+$/);
  await expect(editor.nodes).toHaveCount(4);
  await editor.issuesButton("1 error").click();
  await expect(page.getByRole("menu")).toContainText("“Find passages”: Knowledge base is required");
});
