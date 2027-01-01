import { test } from "node:test";
import assert from "node:assert/strict";
import { generationComplete } from "./review-gate.ts";

test("only review_pending on the latest main version completes", () => {
  const doc = { loaded: true, variant: "main", viewedVersion: 3, latestVersion: 3 };
  assert.equal(generationComplete("review_pending", doc), true);
  for (const stage of ["queued", "running", "transcribed", "authoring", "awaiting_answer", "validation_failed", "failed", "cancelled", "idle", ""]) {
    assert.equal(generationComplete(stage, doc), false, stage);
  }
});

test("older versions, other variants and missing identity never complete", () => {
  assert.equal(generationComplete("review_pending", { loaded: true, variant: "main", viewedVersion: 2, latestVersion: 3 }), false);
  assert.equal(generationComplete("review_pending", { loaded: true, variant: "external", viewedVersion: 3, latestVersion: 3 }), false);
  assert.equal(generationComplete("review_pending", { loaded: true, variant: "main", viewedVersion: 3, latestVersion: null }), false);
  assert.equal(generationComplete("review_pending", { loaded: true, variant: "main", viewedVersion: 3, latestVersion: undefined }), false);
  assert.equal(generationComplete("review_pending", { loaded: false, variant: "main", viewedVersion: 3, latestVersion: 3 }), false);
  assert.equal(generationComplete("review_pending", { loaded: true, variant: "main", viewedVersion: null, latestVersion: 3 }), false);
});
