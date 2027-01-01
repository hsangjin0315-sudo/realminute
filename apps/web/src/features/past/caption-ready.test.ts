import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { captionPlaceholder } from "../../lib/policy.ts";
import type { Session } from "../../types.ts";

const session = (extra: Partial<Session>): Session => ({ session_id: "m", ...extra }) as Session;

describe("captionPlaceholder picks the visibility case", () => {
  it("ready for a preparing meeting, connecting while this device records", () => {
    assert.equal(
      captionPlaceholder(session({ status: "preparing" }), { recordingHere: false, trashed: false }),
      "ready",
    );
    assert.equal(
      captionPlaceholder(session({ status: "recording" }), { recordingHere: true, trashed: false }),
      "connecting",
    );
    assert.equal(
      captionPlaceholder(session({ status: "preparing" }), { recordingHere: true, trashed: false }),
      "connecting",
    );
  });

  it("stays hidden for completed, deleted, trashed, foreign and idle meetings", () => {
    assert.equal(captionPlaceholder(session({ status: "completed" }), { recordingHere: false, trashed: false }), null);
    assert.equal(captionPlaceholder(session({ status: "deleted" }), { recordingHere: false, trashed: false }), null);
    assert.equal(captionPlaceholder(session({ status: "preparing" }), { recordingHere: false, trashed: true }), null);
    assert.equal(captionPlaceholder(session({ status: "recording" }), { recordingHere: false, trashed: false }), null);
    assert.equal(captionPlaceholder(session({ status: "recording" }), { recordingHere: true, trashed: true }), null);
    assert.equal(captionPlaceholder(null, { recordingHere: true, trashed: false }), null);
  });
});
