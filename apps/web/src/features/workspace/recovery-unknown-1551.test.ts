import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { recoveryNotice } from "./workspace-store.ts";

describe("unclassified minutes failure on the past-detail card", () => {
  it("surfaces the server-sent cause and hint for an unknown fail code", () => {
    const card = recoveryNotice({
      phase: "minutes_failed",
      reason_code: "minutes_failed",
      action: "retry_rewrite",
      action_detail: "RuntimeError ...",
      fail_code: "unknown",
      fail_cause: "작업이 끝나지 못했습니다.",
      fail_hint: "자세히에서 기술 내용을 확인하세요.",
    } as never);
    assert.ok(card);
    assert.equal(card.title, "작업이 끝나지 못했습니다.");
    assert.equal(card.detail, "자세히에서 기술 내용을 확인하세요.");
  });

  it("falls back to the generic copy when the unknown failure carries no cause", () => {
    const card = recoveryNotice({
      phase: "minutes_failed",
      reason_code: "minutes_failed",
      action: "retry_rewrite",
      fail_code: "unknown",
    } as never);
    assert.ok(card);
    assert.equal(card.title, "회의록 작업을 완료하지 못했습니다.");
    assert.equal(card.detail, "다시 작성해 주세요.");
  });

  it("keeps the existing copy for a classified fail code", () => {
    const card = recoveryNotice({
      phase: "minutes_failed",
      reason_code: "minutes_failed",
      action: "retry_rewrite",
      fail_code: "transcribe",
      fail_cause: "음성을 글로 옮기지 못했습니다.",
      fail_hint: "다시 작성을 눌러도 같으면 운영자에게 알려 주세요.",
    } as never);
    assert.ok(card);
    assert.equal(card.title, "음성을 글로 옮기지 못했습니다.");
  });
});
