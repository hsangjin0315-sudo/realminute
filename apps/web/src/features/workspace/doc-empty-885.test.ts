import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { docEmptyTitleHidden } from "./review-gate.ts";

describe("wording bundle 885: a failed empty pane says it once", () => {
  it("hides the generic empty title while the failure callout is shown", () => {
    assert.equal(docEmptyTitleHidden("failed", true), true);
    assert.equal(docEmptyTitleHidden("unclear_retry_needed", true), true);
  });

  it("keeps the empty title when no callout repeats it", () => {
    assert.equal(docEmptyTitleHidden("failed", false), false);
    assert.equal(docEmptyTitleHidden("idle", true), false);
    assert.equal(docEmptyTitleHidden("awaiting_answer", true), false);
  });
});
