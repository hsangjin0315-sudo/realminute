import assert from "node:assert/strict";
import { it } from "node:test";
import { editorsOf, fieldHolders, otherEditorNames, peopleOf, type Presence } from "./live-core.ts";
const presence: Presence = { online: ["Demo"], editing: { demo: ["Demo"] },
  editing_screens: { demo: [
    { screen: "screen-a", who: "same-user", name: "Demo" },
    { screen: "screen-b", who: "same-user", name: "Demo" },
  ] }, people: [
    { screen: "screen-a", who: "same-user", name: "Demo", color: 0, sid: "demo", field: "minutes" },
    { screen: "screen-b", who: "same-user", name: "Demo", color: 0, sid: "demo", field: "minutes" },
  ] };
it("same-name and same-user peer screens remain visible", () => {
  assert.equal(editorsOf(presence, "demo").length, 2);
  assert.deepEqual(otherEditorNames(presence, "demo", "screen-a"), ["Demo"]);
  assert.equal(peopleOf(presence, "screen-a")[0].screen, "screen-b");
  assert.equal(fieldHolders(presence, "demo", "screen-a").get("minutes")?.[0].screen, "screen-b");
});
it("legacy names never imply self without a screen identity", () => {
  assert.deepEqual(otherEditorNames({ online: [], editing: { demo: ["Demo"] } }, "demo", "screen-a"), ["Demo"]);
});
