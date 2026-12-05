/**
 * A temp folder of its own for one emulator session.
 *
 * Every Firebase Storage emulator keeps uploaded files in `<os temp>/firebase/storage/blobs` and
 * deletes that folder when it stops. Sessions sharing the OS temp folder (the dev stack, the
 * backend tests, the rules tests, the isolated e2e run) therefore delete each other's files: the
 * next upload in a session still running fails with ENOENT and its Firebase CLI exits — taking
 * the emulators, and whatever they held in memory, with it. Giving each session its own temp
 * folder keeps them apart (Node's `os.tmpdir()` reads TEMP / TMP on Windows, TMPDIR elsewhere).
 */
import { mkdirSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const folder = (name) => join(tmpdir(), `mesh-${name}`);

/** Removes what an earlier session of `name` left behind (its processes must be gone). */
export function clearIsolatedTemp(name) {
  try {
    rmSync(folder(name), { recursive: true, force: true, maxRetries: 3, retryDelay: 200 });
  } catch {
    // Still held by a process that is shutting down: harmless, cleared by the next run.
  }
}

/** Environment variables that give a child process tree the temp folder `mesh-<name>`, emptied. */
export function isolatedTemp(name) {
  clearIsolatedTemp(name);
  const dir = folder(name);
  mkdirSync(dir, { recursive: true });
  return { TEMP: dir, TMP: dir, TMPDIR: dir };
}
