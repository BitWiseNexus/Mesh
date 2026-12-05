#!/usr/bin/env node
/**
 * Starts the Vitest of the package in the current folder: `node ../scripts/run-vitest.mjs run`.
 *
 * On Windows a terminal's folder can have a lower-case drive letter (`d:\…` — VS Code often opens
 * them that way). Vitest started from such a path loads itself twice (once as `d:\…`, once under
 * the canonical `D:\…` its workers resolve) and every test file fails with "Vitest failed to
 * find the runner" (seen with 5.0.3 and 5.1.2). Starting it from the canonical path avoids that;
 * elsewhere this is the same as running `vitest`.
 */
import { realpathSync } from "node:fs";
import { join } from "node:path";
import { pathToFileURL } from "node:url";

const here = realpathSync.native(process.cwd()); // canonical spelling: "D:\…", never "d:\…"
process.chdir(here);
await import(pathToFileURL(join(here, "node_modules", "vitest", "vitest.mjs")).href);
