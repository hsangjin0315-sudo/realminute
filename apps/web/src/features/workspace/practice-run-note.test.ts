import assert from "node:assert/strict";
import { test } from "node:test";
import { emptyNote } from "./review-gate.ts";

test("a finished practice run leaves the meeting reading as not written yet", () => {
  assert.deepEqual(emptyNote("simulated", false, false), emptyNote("idle", false, false));
});
