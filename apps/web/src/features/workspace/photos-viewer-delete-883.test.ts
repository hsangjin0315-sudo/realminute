import { test } from "node:test";
import assert from "node:assert/strict";
import { settleViewerDelete, viewerDeleteMessage } from "./photos.ts";

test("a successful delete moves the viewer to the kept neighbor without an error", () => {
  assert.deepEqual(
    settleViewerDelete({ ok: true, cause: "", name: "b.jpg", count: 3, index: 2 }),
    { closeTo: 1, error: "", errorFor: null },
  );
  assert.deepEqual(
    settleViewerDelete({ ok: true, cause: "", name: "a.jpg", count: 3, index: 0 }),
    { closeTo: 0, error: "", errorFor: null },
  );
});

test("a successful delete of the last photo closes the viewer", () => {
  assert.deepEqual(
    settleViewerDelete({ ok: true, cause: "", name: "only.jpg", count: 1, index: 0 }),
    { closeTo: null, error: "", errorFor: null },
  );
  assert.deepEqual(
    settleViewerDelete({ ok: true, cause: "", name: "b.jpg", count: 2, index: null }),
    { closeTo: null, error: "", errorFor: null },
  );
});

test("a failed delete keeps the same photo open with its cause", () => {
  assert.deepEqual(
    settleViewerDelete({ ok: false, cause: "network loss", name: "b.jpg", count: 3, index: 1 }),
    { closeTo: null, error: "network loss", errorFor: "b.jpg" },
  );
});

test("the viewer shows the failure only on the photo that failed", () => {
  assert.equal(viewerDeleteMessage("b.jpg", "b.jpg", "network loss"), "network loss");
  assert.equal(viewerDeleteMessage("b.jpg", "c.jpg", "network loss"), "");
  assert.equal(viewerDeleteMessage(null, "b.jpg", "network loss"), "");
  assert.equal(viewerDeleteMessage("b.jpg", undefined, "network loss"), "");
  assert.equal(viewerDeleteMessage("b.jpg", "b.jpg", ""), "");
});
