import assert from "node:assert/strict";
import { test } from "node:test";
import { rebuildRecommendation } from "./rebuild-recommendation.ts";

const unchanged = {
  speech_language_changed: false,
  transcript_changed: false,
  meeting_info_changed: false,
};

test("recommend the matching actions and name all known changes once", () => {
  const reasons = { speech_language_changed: true, transcript_changed: true, meeting_info_changed: true };
  const both = rebuildRecommendation(reasons, true, true);
  assert.equal(both.text, "대화 언어 설정과 회의 정보가 바뀌었고 새 녹취록이 저장됐습니다. 녹취록을 먼저 다시 전사하는 것을 추천합니다.");
  assert.equal(both.transcribe, true);
  assert.equal(both.write, true);

  assert.deepEqual(rebuildRecommendation({ ...reasons, meeting_info_changed: null }, true, true), {
    transcribe: true, write: true,
    text: "대화 언어 설정이 바뀌었고 새 녹취록이 저장됐습니다. 녹취록을 먼저 다시 전사하는 것을 추천합니다.",
  });
});

test("hide unknown and unavailable actions while retaining actionable reasons", () => {
  assert.deepEqual(rebuildRecommendation({
    ...unchanged, speech_language_changed: true, transcript_changed: null,
  }, false, true), { transcribe: false, write: false, text: "" });

  assert.deepEqual(rebuildRecommendation({
    speech_language_changed: false, transcript_changed: true, meeting_info_changed: true,
  }, true, true), {
    transcribe: false, write: true,
    text: "새 녹취록과 변경한 회의 정보를 반영하려면 회의록 다시 작성을 추천합니다.",
  });
});
