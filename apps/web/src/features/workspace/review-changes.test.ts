import { test } from "node:test";
import assert from "node:assert/strict";
import { groupChanges, parseReviewChanges, reviewedFrom } from "./review-changes.ts";

test("a reviewed version is known only by its source version", () => {
  assert.equal(reviewedFrom({ version: 2, trace: { review: { of_version: 1 } } }), 1);
  assert.equal(reviewedFrom({ version: 1 }), null);
  assert.equal(reviewedFrom(undefined), null);
});

test("items with neither side and unknown sources are dropped", () => {
  const d = parseReviewChanges({ source: "x", changes: [{ before: "", after: "" }, { after: "새 문장", type: 3 }, null] });
  assert.equal(d.source, "none");
  assert.deepEqual(d.changes, [{ type: "", section: "", before: "", after: "새 문장", reason: "" }]);
});

test("changes are grouped by type in a fixed order with untyped items last", () => {
  const mk = (type: string) => ({ type, section: "", before: "a", after: "b", reason: "" });
  const groups = groupChanges([mk("표현 다듬기"), mk(""), mk("사실 정정"), mk("사실 정정")]);
  assert.deepEqual(groups.map((g) => [g.type, g.items.length]), [["사실 정정", 2], ["표현 다듬기", 1], ["그 밖", 1]]);
});
