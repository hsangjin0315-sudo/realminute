import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { emptyNote } from "./review-gate.ts";

describe("cancelled meeting without minutes (issue 442)", () => {
  it("shows the idle note with a remake action instead of 'working'", () => {
    assert.deepEqual(emptyNote("cancelled", false, false), {
      body: "아직 회의록이 없습니다.",
      offerMake: true,
      failed: false,
    });
  });

  it("keeps the silent-audio note when the recording has no sound", () => {
    assert.deepEqual(emptyNote("cancelled", false, true), {
      body: "소리가 없는 녹음입니다.",
      offerMake: true,
      failed: false,
    });
  });

  it("hides the remake action while transcript recovery owns the note", () => {
    const state = emptyNote("cancelled", true, false);
    assert.equal(state.body, "아직 회의록이 없습니다.");
    assert.equal(state.offerMake, false);
  });

  it("leaves every other stage exactly as before", () => {
    assert.deepEqual(emptyNote("idle", false, false), {
      body: "아직 회의록이 없습니다.",
      offerMake: true,
      failed: false,
    });
    assert.deepEqual(emptyNote("", false, false), {
      body: "아직 회의록이 없습니다.",
      offerMake: true,
      failed: false,
    });
    assert.deepEqual(emptyNote("failed", false, false), {
      body: "작업이 끝나지 못했습니다.",
      offerMake: true,
      failed: true,
    });
    assert.deepEqual(emptyNote("unclear_retry_needed", false, false), {
      body: "작업이 끝나지 못했습니다.",
      offerMake: true,
      failed: true,
    });
    assert.deepEqual(emptyNote("awaiting_answer", false, false), {
      body: "확인 질문에 답하면 작성합니다.",
      offerMake: false,
      failed: false,
    });
    for (const working of ["queued", "running", "transcribed", "authoring"]) {
      assert.deepEqual(emptyNote(working, false, false), {
        body: "작성 중입니다.",
        offerMake: false,
        failed: false,
      });
    }
  });
});
