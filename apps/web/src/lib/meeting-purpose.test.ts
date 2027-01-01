import assert from "node:assert/strict";
import { test } from "node:test";
import { meetingPurposeLabel, purposeRowText, versionPurposeText } from "./meeting-purpose.ts";

test("unknown and missing classifications read differently", () => {
  assert.equal(meetingPurposeLabel("unknown"), "판단 보류");
  assert.equal(meetingPurposeLabel(undefined), "아직 분류되지 않음");
  assert.equal(versionPurposeText({ meeting_purpose: "unknown", meeting_purpose_mode: "auto" }), "판단 보류");
  assert.equal(versionPurposeText(undefined), "아직 분류되지 않음");
});

test("version text names how the purpose was set", () => {
  assert.equal(versionPurposeText({ meeting_purpose: "cooperation", meeting_purpose_mode: "auto" }), "협력·사업 협의 · 자동");
  assert.equal(versionPurposeText({ meeting_purpose: "progress", meeting_purpose_mode: "manual" }), "업무·진행 점검 · 직접 선택");
  assert.equal(
    versionPurposeText({ meeting_purpose: "research", meeting_purpose_mode: "auto", meeting_purpose_source: "backfill" }),
    "현황·수요 파악 · 자동(소급, 본문 반영 전)",
  );
});

test("row adds the next-writing setting only when it differs", () => {
  const auto = { meeting_purpose: "cooperation", meeting_purpose_mode: "auto" };
  const manual = { meeting_purpose: "progress", meeting_purpose_mode: "manual" };
  assert.equal(purposeRowText(auto, "auto"), "협력·사업 협의 · 자동");
  assert.equal(purposeRowText(auto, "advisory"), "협력·사업 협의 · 자동 · 다음 작성은 결과 설명·자문");
  assert.equal(purposeRowText(manual, "progress"), "업무·진행 점검 · 직접 선택");
  assert.equal(purposeRowText(manual, "auto"), "업무·진행 점검 · 직접 선택 · 다음 작성은 자동 추천");
});
