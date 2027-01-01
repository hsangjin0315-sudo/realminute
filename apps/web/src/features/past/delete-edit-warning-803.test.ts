// #803: 다른 사람이 편집 중인 회의 삭제 경고 + 편집자 화면 초안 안내.
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { otherEditorNames, type Presence } from "../../lib/live-core.ts";

describe("delete warning names another editor (#803)", () => {
  it("lists other screens and hides my own screen", () => {
    const presence = {
      online: [],
      editing: {},
      people: [],
      editing_screens: {
        s1: [
          { screen: "aaaa", who: "w-a", name: "서진" },
          { screen: "bbbb", who: "w-b", name: "지호" },
        ],
      },
    } as unknown as Presence;
    assert.deepEqual(otherEditorNames(presence, "s1", "aaaa"), ["지호"]);
    assert.deepEqual(otherEditorNames(presence, "s1", "bbbb"), ["서진"]);
    assert.deepEqual(otherEditorNames(presence, "s2", "aaaa"), []);
  });

  it("DeleteDialog warns with the other editor's name", () => {
    const src = readFileSync(join(import.meta.dirname, "DeleteDialog.tsx"), "utf8");
    assert.ok(src.includes("liveStore"), "dialog reads the live presence");
    assert.ok(src.includes("otherEditorNames"), "dialog lists other editors, not just my own view");
    assert.ok(src.includes("님이 편집 중입니다"), "dialog names the editor being warned about");
  });
});

describe("trashed editor keeps draft guidance (#803)", () => {
  it("moved-to-trash notice tells the draft is kept and where to resume", () => {
    const src = readFileSync(join(import.meta.dirname, "MeetingNotices.tsx"), "utf8");
    const at = src.indexOf("휴지통으로 옮겨졌고");
    assert.notEqual(at, -1, "moved-to-trash branch exists");
    const branch = src.slice(Math.max(0, at - 500), at + 2000);
    assert.ok(branch.includes("보존"), "notice says the in-progress content is preserved");
    assert.ok(branch.includes("초안"), "notice names the unsaved draft");
    assert.ok(branch.includes("휴지통에서 복원"), "notice tells how to resume from trash");
  });
});
