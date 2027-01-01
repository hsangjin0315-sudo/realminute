// #470: 회의 정보 되돌리기/다시 적용이 실패하면 눈에도 보이는 한 줄 오류(서버 사유 포함)와
// 다시 시도 안내가 나타나야 한다. 이전에는 sr-only 고정 문구만 있어 화면에 아무것도 보이지 않았다.
import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { ApiError, errMsg } from "../../lib/api.ts";

describe("row undo failure (#470)", () => {
  it("surfaces the server cause for a 503 undo rejection", () => {
    const cause = "서버가 바빠 되돌리지 못했습니다";
    assert.equal(errMsg(new ApiError(cause, 503, { ok: false, error: cause })), cause);
  });
});
