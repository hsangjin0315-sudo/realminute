import assert from "node:assert/strict";
import { describe, it } from "node:test";

import { holdDeleteCancelNotice, holdDeleteLabel } from "./hold-delete.ts";

describe("hold-to-delete screen-reader states", () => {
  it("names the idle, holding and busy states for assistive tech", () => {
    assert.equal(holdDeleteLabel(false, false), "길게 눌러 삭제");
    assert.equal(holdDeleteLabel(false, true), "계속 누르세요");
    assert.equal(holdDeleteLabel(true, false), "삭제 중…");
    assert.equal(holdDeleteLabel(true, true), "삭제 중…");
  });

  it("announces only an interrupted hold, never idle, holding or busy", () => {
    assert.equal(holdDeleteCancelNotice(false, false, false), "");
    assert.equal(holdDeleteCancelNotice(false, false, true), "");
    assert.equal(holdDeleteCancelNotice(true, false, true), "");
    assert.equal(holdDeleteCancelNotice(true, true, false), "");
    assert.equal(
      holdDeleteCancelNotice(true, false, false),
      "삭제를 취소했습니다. 다시 삭제하려면 길게 누르세요.",
    );
  });

  it("the cancelled notice states the outcome and the next action", () => {
    const notice = holdDeleteCancelNotice(true, false, false);
    assert.match(notice, /취소/);
    assert.match(notice, /길게 누르세요/);
  });
});
