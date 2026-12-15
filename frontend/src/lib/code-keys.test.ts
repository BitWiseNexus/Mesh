import { describe, expect, it } from "vitest";

import { codeKeyEdit } from "./code-keys";

/** Presses `key` in `text`, where `|` marks the caret (or both ends of the selection). */
function press(text: string, key: "Tab" | "Enter", shift = false): string {
  const start = text.indexOf("|");
  const rest = text.slice(0, start) + text.slice(start + 1);
  const second = rest.indexOf("|");
  const plain = second === -1 ? rest : rest.slice(0, second) + rest.slice(second + 1);
  const end = second === -1 ? start : second;
  const edit = codeKeyEdit(plain, start, end, key, shift);
  if (!edit) return "(unchanged)";
  const after = plain.slice(0, edit.from) + edit.insert + plain.slice(edit.to);
  const marks =
    edit.selectFrom === edit.selectTo ? [edit.selectFrom] : [edit.selectFrom, edit.selectTo];
  return marks.reduceRight((s, at) => `${s.slice(0, at)}|${s.slice(at)}`, after);
}

describe("codeKeyEdit", () => {
  it("Enter keeps the indentation, and goes one level deeper after a colon", () => {
    expect(press("x = 1|", "Enter")).toBe("x = 1\n|");
    expect(press("def main():|", "Enter")).toBe("def main():\n    |");
    expect(press("    if x:  |", "Enter")).toBe("    if x:  \n        |");
    expect(press("    return x|\nmore", "Enter")).toBe("    return x\n    |\nmore");
    expect(press("\tvalue = 1|", "Enter")).toBe("\tvalue = 1\n\t|");
    // Splitting a line: what's after the caret moves down, indented like the line.
    expect(press("    a = [|1, 2]", "Enter")).toBe("    a = [\n    |1, 2]");
    // Only what's before the caret counts for the colon.
    expect(press("    x|: int", "Enter")).toBe("    x\n    |: int");
    // A selection is replaced.
    expect(press("a = |123|", "Enter")).toBe("a = \n|");
  });

  it("Tab moves to the next stop", () => {
    expect(press("|x", "Tab")).toBe("    |x");
    expect(press("ab|", "Tab")).toBe("ab  |");
    expect(press("    |", "Tab")).toBe("        |");
    expect(press("a\n  |b", "Tab")).toBe("a\n    |b");
    expect(press("a |bc| d", "Tab")).toBe("a   | d"); // replaces a selection within a line
  });

  it("Tab indents every selected line, leaving empty ones alone", () => {
    expect(press("|a\n\n  b|\nc", "Tab")).toBe("|    a\n\n      b|\nc");
    // From the middle of one line to the middle of another: both whole lines.
    expect(press("x\nfo|o\nba|r\ny", "Tab")).toBe("x\n|    foo\n    bar|\ny");
    // A selection that ends at the start of a line doesn't take that line along.
    expect(press("|a\nb\n|c", "Tab")).toBe("|    a\n    b|\nc");
  });

  it("Shift+Tab takes one level off", () => {
    expect(press("        x|", "Tab", true)).toBe("    x|");
    expect(press("  x|", "Tab", true)).toBe("x|"); // less than a level: what there is
    expect(press("\tx|", "Tab", true)).toBe("x|");
    expect(press("  |  x", "Tab", true)).toBe("|x"); // the caret never leaves its line
    expect(press("a\n    b|", "Tab", true)).toBe("a\nb|");
    expect(press("|    a\n      b\nc|", "Tab", true)).toBe("|a\n  b\nc|");
    expect(press("x|", "Tab", true)).toBe("(unchanged)");
    expect(press("|a\nb|", "Tab", true)).toBe("(unchanged)");
  });
});
