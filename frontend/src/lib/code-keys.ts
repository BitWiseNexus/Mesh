/**
 * What Tab and Enter do in a code field (a plain textarea): indent like a code editor.
 *
 * - Enter keeps the line's indentation, one level deeper after a line ending in ":".
 * - Tab moves to the next indentation stop; with several lines selected it indents them all.
 * - Shift+Tab takes one level off the line(s).
 *
 * Pure: returns the replacement to make, or null to leave the key to the browser.
 */

export const INDENT = "    ";

export interface CodeEdit {
  /** Replace the text between `from` and `to`… */
  from: number;
  to: number;
  /** …with this, */
  insert: string;
  /** then select this range (a caret when both are the same). */
  selectFrom: number;
  selectTo: number;
}

const lineStartOf = (text: string, index: number) => text.lastIndexOf("\n", index - 1) + 1;

export function codeKeyEdit(
  text: string,
  start: number,
  end: number,
  key: "Tab" | "Enter",
  shift = false,
): CodeEdit | null {
  const lineStart = lineStartOf(text, start);

  if (key === "Enter") {
    const before = text.slice(lineStart, start);
    const indent = /^[ \t]*/.exec(before)?.[0] ?? "";
    const deeper = before.trimEnd().endsWith(":") ? INDENT : "";
    const insert = `\n${indent}${deeper}`;
    const caret = start + insert.length;
    return { from: start, to: end, insert, selectFrom: caret, selectTo: caret };
  }

  const severalLines = text.slice(start, end).includes("\n");
  if (!shift && !severalLines) {
    const column = start - lineStart;
    const insert = " ".repeat(INDENT.length - (column % INDENT.length));
    const caret = start + insert.length;
    return { from: start, to: end, insert, selectFrom: caret, selectTo: caret };
  }

  // Whole lines: from the start of the first to the end of the last one the selection touches
  // (a selection ending right at the start of a line doesn't include that line).
  const lastTouched = severalLines && text[end - 1] === "\n" ? end - 1 : end;
  const nextBreak = text.indexOf("\n", lastTouched);
  const blockEnd = nextBreak === -1 ? text.length : nextBreak;
  const lines = text.slice(lineStart, blockEnd).split("\n");
  const changed = lines.map((line) => {
    if (!shift) return line.trim() ? INDENT + line : line;
    if (line.startsWith("\t")) return line.slice(1);
    return line.slice(Math.min(INDENT.length, line.length - line.trimStart().length));
  });
  const insert = changed.join("\n");
  if (insert === lines.join("\n")) return null;
  if (severalLines) {
    return { from: lineStart, to: blockEnd, insert, selectFrom: lineStart, selectTo: lineStart + insert.length };
  }
  // One line, Shift+Tab: the caret stays on the same character.
  const removed = lines[0].length - changed[0].length;
  const caret = Math.max(lineStart, start - removed);
  return { from: lineStart, to: blockEnd, insert, selectFrom: caret, selectTo: caret };
}
