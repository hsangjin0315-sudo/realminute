import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { failureText } from "./fail-cause.ts";

describe("failureText", () => {
  it("joins cause and hint and keeps the technical detail apart", () => {
    const t = failureText({ phase: "minutes_failed", action_detail: "raw", fail_cause: "작성이 시간 안에 끝나지 않았습니다.", fail_hint: "다시 작성을 누르세요.", fail_detail: "timeout 600s" });
    assert.deepEqual(t, { line: "작성이 시간 안에 끝나지 않았습니다. 다시 작성을 누르세요.", detail: "timeout 600s" });
  });
  it("returns null for older servers without the fields or other phases", () => {
    assert.equal(failureText({ phase: "minutes_failed", action_detail: "raw" }), null);
    assert.equal(failureText({ phase: "blocked", fail_cause: "x" }), null);
    assert.equal(failureText(null), null);
  });
  it("tolerates a missing hint and detail", () => {
    assert.deepEqual(failureText({ phase: "minutes_failed", fail_cause: "x" }), { line: "x 회의록 탭의 「다시 작성」으로 재시도해 주세요.", detail: "" });
  });
});
