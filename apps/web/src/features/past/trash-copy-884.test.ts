import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { DELETE_TRASH_RESTORE_HINT, TRASH_STATUS_LABEL } from "./trash-copy.ts";
import { DISCARD_SEALED_TRASH_TEXT, DISCARD_TRASH_TEXT } from "../new/flow.ts";
import { EMPTY_PROJECT_OPTION_LABEL } from "../note/options.ts";
import { saveKind } from "../note/save-state.ts";

describe("trash has one name", () => {
  it("filter and delete dialog call it the trash and restore by restoration", () => {
    assert.equal(TRASH_STATUS_LABEL, "휴지통");
    assert.equal(DELETE_TRASH_RESTORE_HINT, "30일 안에 「휴지통」에서 복원할 수 있습니다.");
  });
  it("cancelled recordings point at the trash and promise restoration", () => {
    assert.equal(DISCARD_TRASH_TEXT, "녹음을 취소했습니다. 목록의 「휴지통」에서 30일 안에 복원할 수 있습니다.");
    assert.equal(DISCARD_SEALED_TRASH_TEXT, "녹음을 취소했습니다. 서버가 받으면 목록의 「휴지통」으로 옮깁니다(30일 안에 복원할 수 있습니다).");
  });
});

describe("empty project option", () => {
  it("uses the learned words on every screen", () => {
    assert.equal(EMPTY_PROJECT_OPTION_LABEL, "선택 안 함(운영회의 등)");
  });
});

describe("trash save message", () => {
  it("still counts as failed", () => {
    assert.equal(saveKind("이 회의는 휴지통으로 옮겨졌습니다."), "failed");
  });
});
