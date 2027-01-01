import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { noticeRole, noticeToneLabel } from "./notice-role.ts";

describe("notice politeness follows one rule", () => {
  it("only danger interrupts", () => {
    assert.equal(noticeRole("danger"), "alert");
    assert.equal(noticeRole("warn"), "status");
    assert.equal(noticeRole("neutral"), "status");
    assert.equal(noticeRole("brand"), "status");
  });

  it("severity is named, not carried by colour alone", () => {
    assert.equal(noticeToneLabel("danger"), "오류");
    assert.equal(noticeToneLabel("warn"), "경고");
    assert.equal(noticeToneLabel("neutral"), null);
    assert.equal(noticeToneLabel("brand"), null);
  });
});
