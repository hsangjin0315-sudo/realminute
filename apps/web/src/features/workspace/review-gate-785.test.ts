import assert from "node:assert/strict";
import { test } from "node:test";
import { readFileSync } from "node:fs";
import { otherEditorNames, type Presence } from "../../lib/live-core.ts";
import { coEditBlockReason, editBlockReason } from "./review-gate.ts";

const open = { currentVariant: "main", currentVersion: 3, latestVersion: 3, stage: "review_pending" };

const presence: Presence = {
  online: ["Ana", "Ben"], editing: {}, people: [],
  editing_screens: { s1: [{ screen: "scr-b", who: "who-b", name: "이름 없음" }] },
};

test("no co-editor means no block", () => {
  assert.equal(coEditBlockReason(undefined), "");
  assert.equal(coEditBlockReason([]), "");
  assert.equal(editBlockReason({ ...open, coEditors: [] }), "");
});

test("the block reason names the live co-editor", () => {
  const names = otherEditorNames(presence, "s1", "scr-a");
  assert.deepEqual(names, ["익명 scr-"]);
  const reason = coEditBlockReason(names);
  assert.match(reason, /익명 scr-/);
  assert.match(reason, /고치는 중/);
  assert.equal(editBlockReason({ ...open, coEditors: names }), reason);
});

test("several co-editors are all named", () => {
  const reason = coEditBlockReason(["Demo", "Ana"]);
  assert.match(reason, /Demo님/);
  assert.match(reason, /Ana님/);
});

test("my own screen never blocks me", () => {
  assert.deepEqual(otherEditorNames(presence, "s1", "scr-b"), []);
});

test("existing blocks keep their reasons ahead of the co-editor lock", () => {
  const reason = editBlockReason({ ...open, currentVersion: 2, latestVersion: 3, coEditors: ["Demo"] });
  assert.match(reason, /v3/);
  assert.doesNotMatch(reason, /Demo/);
});

test("the detail header locks Edit on a live co-editor with a visible reason", () => {
  const src = readFileSync(new URL("../past/DetailHeader.tsx", import.meta.url), "utf8");
  assert.ok(src.includes("otherEditorNames"), "header reads the live co-editors");
  assert.ok(src.includes("coEditors"), "header feeds them into the edit gate");
  assert.ok(src.includes("editBlockReason({"), "header turns the co-editors into the named reason");
  assert.ok(src.includes("disabled={!!editBlock}"), "the named reason disables Edit");
  assert.ok(src.includes('title={editBlock || "편집"}'), "the named reason replaces the plain title");
});
