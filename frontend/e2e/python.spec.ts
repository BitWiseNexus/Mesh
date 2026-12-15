import { execSync } from "node:child_process";

import { expect, test } from "./helpers";

// Python Code runs in Docker containers started by the backend.
const docker = (() => {
  try {
    execSync("docker info", { stdio: "ignore", timeout: 20_000 });
    return true;
  } catch {
    return false;
  }
})();

test("the code field indents like a code editor", async ({ editor, page }) => {
  await editor.open();
  await editor.drop("Python Code", 420, 650);
  const code = editor.settings.getByLabel("Code");
  await code.fill("");
  await code.pressSequentially("def main(text: str):");
  await page.keyboard.press("Enter");
  await code.pressSequentially("if text:");
  await page.keyboard.press("Enter");
  await code.pressSequentially("return 1");
  await page.keyboard.press("Enter");
  await page.keyboard.press("Shift+Tab");
  await code.pressSequentially("return 0");
  await expect(code).toHaveValue(
    "def main(text: str):\n    if text:\n        return 1\n    return 0",
  );
  await expect(code).toBeFocused(); // Tab stayed in the code…
  await page.keyboard.press("Control+z");
  await expect(code).not.toHaveValue(/return 0$/); // …and undo still works
  // Esc, then Tab, moves on to the next field.
  await page.keyboard.press("Escape");
  await page.keyboard.press("Tab");
  await expect(code).not.toBeFocused();
  await editor.save(); // what was typed is what's saved
  const draft = await editor.draft();
  const node = draft.nodes.find((n: { type: string }) => n.type === "tool_python");
  expect(node.data.code).toMatch(/^def main\(text: str\):\n {4}if text:\n {8}return 1\n/);
});

test("an agent runs Python code in the sandbox", async ({ editor, page }) => {
  test.skip(!docker && !process.env.CI, "needs a running Docker daemon");
  test.setTimeout(120_000); // the first run may download the Python image

  await editor.open();
  await editor.drop("Agent", 420, 150);
  // The test model that calls every tool it has, passing the flow's input.
  await editor.settings.getByRole("combobox", { name: /^Model/ }).fill("mock/tools");
  await page.keyboard.press("Escape");
  await editor.drop("Python Code", 420, 700);
  // A new node comes with code that works, and says how it becomes a tool.
  const code = editor.settings.getByLabel("Code");
  await expect(code).toHaveValue(/^def main\(text: str\) -> dict:/);
  await expect(editor.settings).toContainText("its parameters are the tool's arguments");
  await editor.connect(editor.handle("Manual Trigger", "out", "source"), editor.handle("Agent", "in", "target"));
  await editor.connect(editor.handle("Agent", "out", "source"), editor.handle("Output", "in", "target"));
  await editor.connect(editor.handle("Agent", "tools", "source"), editor.handle("Python Code", "tool", "target"));
  await editor.node("Manual Trigger").click();
  await editor.settings.getByLabel("Input").fill("three little words");
  await editor.readyToRun();

  const run = page.getByRole("button", { name: "Run", exact: true });
  const runPanel = page.getByRole("region", { name: "Run" });
  const status = runPanel.getByRole("status", { name: "Run status" });
  await run.click();
  await expect(status).toHaveText("Succeeded", { timeout: 90_000 });
  // The agent (the test model) reports what the tool returned.
  const result = runPanel.getByRole("listitem", { name: "Agent output" });
  await expect(result).toContainText('Tool results: python: {"words": 3, "characters": 18}');
  await expect(
    editor.node("Python Code").getByRole("img", { name: "Run status: Succeeded" }),
  ).toBeVisible();

  // What the code prints is in the log; an error in it goes back to the agent with its line.
  await editor.node("Python Code").click();
  await code.fill(
    'def main(text: str):\n    print("checking", text)\n    return {"first": text.split()[5]}\n',
  );
  await editor.readyToRun();
  await run.click();
  await expect(status).toHaveText("Succeeded", { timeout: 60_000 });
  await expect(result).toContainText("The code failed: IndexError: list index out of range (line 3)");
  await runPanel.getByRole("tab", { name: "Logs" }).click();
  await expect(runPanel.getByRole("list", { name: "Run log" })).toContainText(
    "print: checking three little words",
  );

  // Code that can't work is refused before anything runs (the browser logs the 422).
  page.removeAllListeners("console");
  await code.fill("def main(text: str)\n    return text\n");
  await editor.readyToRun();
  await run.click();
  await expect(runPanel).toContainText("“Python Code”: The code has a syntax error on line 1");
});
