import assert from "node:assert/strict";
import { test } from "node:test";
import { createCancelGuard } from "./cancel-guard.ts";

test("cancel guard #726: late awaiting_answer is suppressed after a successful cancel", () => {
  let t = 1000000;
  const g = createCancelGuard(() => t, 3000);
  g.begin();
  g.end(true);
  t += 1000;
  assert.equal(g.shouldIgnoreStage("authoring"), true);
  assert.equal(g.shouldIgnoreStage("awaiting_answer"), true);
  assert.equal(g.shouldIgnoreStage("transcript_low"), true);
  assert.equal(g.shouldIgnoreStage("cancelled"), false);
  t += 3000;
  assert.equal(g.shouldIgnoreStage("awaiting_answer"), false);
});
