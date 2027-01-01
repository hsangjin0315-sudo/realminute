// Python's standalone suite runs before npm ci. The cross-runtime contract is
// mandatory here, after this web suite's declared dependencies are installed.
import { it } from "node:test";
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { delimiter, join } from "node:path";

it("generated note requests and reconnect frames cross the real receiver safely", { timeout: 240000 }, () => {
  const root = fileURLToPath(new URL("../../../../../", import.meta.url));
  const result = spawnSync(process.env.PYTHON ?? "python3", [
    "server/tests/note_incarnation_receiver.py",
  ], {
    cwd: root,
    env: { ...process.env, PYTHONPATH: [join(root, "server/src"), join(root, "connect/src"), process.env.PYTHONPATH].filter(Boolean).join(delimiter) },
    encoding: "utf8", timeout: 230000,
  });
  assert.ifError(result.error);
  assert.equal(result.status, 0, result.stdout + result.stderr);
});
