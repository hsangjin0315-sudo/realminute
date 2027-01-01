import { describe, it } from "node:test";
import assert from "node:assert/strict";
import {
  STAGE_META,
  badgeOf,
  describeSession,
  followerRecordingLabel,
  withoutBadgeRepeat,
  workNow,
} from "./policy.ts";

describe("wording bundle 885: one word per step and state", () => {
  it("names the transcription step 전사 in the dock status and the work line", () => {
    assert.equal(STAGE_META.running.text, "전사 중");
    assert.equal(workNow("running"), "녹음을 글로 옮기는 중입니다(전사).");
  });

  it("names waiting questions 확인 질문, keeping 답변 필요 only as the list status", () => {
    assert.equal(STAGE_META.awaiting_answer.text, "확인 질문");
  });

  it("names minutes-ready 작성 완료 everywhere", () => {
    assert.equal(STAGE_META.review_pending.text, "작성 완료");
  });

  it("describes running work as 전사 without mixing in 작성", () => {
    assert.equal(describeSession({ session_id: "s", transcribe_status: "transcribing" }), "전사 중");
  });

  it("avoids the 마침 noun for an own-device seal in progress", () => {
    const rec = { session_id: "s", status: "recording", recording_relay: "cloud" };
    assert.equal(
      describeSession({ ...rec, relay_sealed: true, relay_behind_parts: 0 }),
      "마치는 중 · 서버로 옮기는 중",
    );
    assert.equal(
      followerRecordingLabel({ ...rec, relay_sealed: true } as never),
      "마치는 중 · 서버로 옮기는 중",
    );
  });

  it("says a failed row 문제 발생, the same word as its badge", () => {
    const row = { session_id: "s", status: "completed", review_stage: "failed" };
    assert.equal(describeSession(row as never), "문제 발생");
    assert.deepEqual(badgeOf({ ...row, status_bucket: "failed" } as never), {
      text: "문제 발생",
      tone: "danger",
    });
    assert.equal(
      describeSession({ ...row, minutes_current_version: 2 } as never),
      "문제 발생 (기존 판본 v2 보존)",
    );
  });

  it("states the row status once: the description drops the badge word", () => {
    assert.equal(withoutBadgeRepeat("작성 완료", "작성 완료 (판본 v2)"), "(판본 v2)");
    assert.equal(withoutBadgeRepeat("작성 완료", "작성 완료"), "");
    assert.equal(
      withoutBadgeRepeat("문제 발생", "문제 발생 (기존 판본 v2 보존)"),
      "(기존 판본 v2 보존)",
    );
    assert.equal(withoutBadgeRepeat("진행 중", "녹음 완료"), "녹음 완료");
  });
});
