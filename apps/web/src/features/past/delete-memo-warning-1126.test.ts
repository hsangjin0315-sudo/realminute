import { describe, it } from "node:test";
import assert from "node:assert/strict";
import {
  memoEditorsOf,
  otherEditorNames,
  otherMemoEditorNames,
  type Presence,
} from "../../lib/live-core.ts";

function presence(people: NonNullable<Presence["people"]>): Presence {
  return { online: [], editing: {}, people };
}

describe("memo editors are visible alongside minutes editors", () => {
  it("lists screens focused in a memo block of the same meeting", () => {
    const p = presence([
      { screen: "scr-b", who: "w-b", name: "지호", color: 1, sid: "s1", field: "memo:block-2" },
      { screen: "scr-c", who: "w-c", name: "서진", color: 2, sid: "s1", field: "memo:block-9" },
    ]);
    assert.deepEqual(memoEditorsOf(p, "s1").map((e) => e.name), ["서진", "지호"]);
    assert.deepEqual(otherMemoEditorNames(p, "s1", "scr-a"), ["서진", "지호"]);
  });

  it("hides my own screen but keeps screens without an identity", () => {
    const p = presence([
      { screen: "scr-a", who: "w-a", name: "나", color: 0, sid: "s1", field: "memo:block-1" },
      { who: "w-x", name: "이움", color: 3, sid: "s1", field: "memo:block-3" },
    ]);
    assert.deepEqual(otherMemoEditorNames(p, "s1", "scr-a"), ["이움"]);
  });

  it("ignores other meetings and boxes that are not memo blocks", () => {
    const p = presence([
      { screen: "scr-b", who: "w-b", name: "지호", color: 1, sid: "s2", field: "memo:block-2" },
      { screen: "scr-c", who: "w-c", name: "서진", color: 2, sid: "s1", field: "minutes" },
      { screen: "scr-d", who: "w-d", name: "민준", color: 3, sid: "s1", field: "" },
      { screen: "scr-e", who: "w-e", name: "하윤", color: 4, sid: "s1", field: "info:title" },
    ]);
    assert.deepEqual(memoEditorsOf(p, "s1"), []);
    assert.deepEqual(otherMemoEditorNames(p, "s1", "scr-a"), []);
  });

  it("counts one screen once and labels an unnamed screen", () => {
    const p = presence([
      { screen: "scr-b", who: "w-b", name: "이름 없음", color: 1, sid: "s1", field: "memo:block-2" },
      { screen: "scr-b", who: "w-b", name: "이름 없음", color: 1, sid: "s1", field: "memo:block-5" },
    ]);
    assert.deepEqual(otherMemoEditorNames(p, "s1", "scr-a"), ["익명 scr-"]);
  });

  it("minutes editors still come only from the edit room", () => {
    const p: Presence = {
      online: [],
      editing: {},
      people: [
        { screen: "scr-b", who: "w-b", name: "지호", color: 1, sid: "s1", field: "memo:block-2" },
      ],
      editing_screens: {
        s1: [{ screen: "scr-c", who: "w-c", name: "서진" }],
      },
    };
    assert.deepEqual(otherEditorNames(p, "s1", "scr-a"), ["서진"]);
    assert.deepEqual(otherMemoEditorNames(p, "s1", "scr-a"), ["지호"]);
    assert.deepEqual(otherEditorNames(p, "s1", "scr-c"), []);
    assert.deepEqual(otherMemoEditorNames(p, "s1", "scr-b"), []);
  });

  it("no editors anywhere means no warning names", () => {
    const p = presence([]);
    assert.deepEqual(otherMemoEditorNames(p, "s1", "scr-a"), []);
    assert.deepEqual(memoEditorsOf(p, "s1"), []);
  });
});
