import { describe, it } from "node:test";
import assert from "node:assert/strict";
import type { Session } from "../../types.ts";
import { issueBadgeText, issueDetailText, issueGuidance, issueRangeText, languageCoversLow, recordingIssues } from "./recording-issues.ts";

const gap = (label = "녹음 일부 빠짐 · 네트워크 끊김") => ({
  kind: "audio_gap", label, detail: "네트워크가 끊겨 10–15번 조각이 서버에 도착하지 않아 빠진 채로 작성합니다.",
  ranges: [["00:00:10", "00:00:16"] as [string, string]],
  fallback: "이어보내기 재시도 후 빠진 구간을 제외하고 계속", outcome: "partial", at: "2026-10-14T00:00:00",
});
const s = (recording_issues: Session["recording_issues"]) => ({ session_id: "x", recording_issues }) as Session;

describe("recording issues display", () => {
  it("shows nothing when there are no issues", () => {
    assert.equal(issueBadgeText(s(undefined)), null);
    assert.equal(issueBadgeText(s([])), null);
    assert.deepEqual(recordingIssues(s(null)), []);
  });

  it("badges the first label and counts the rest", () => {
    assert.equal(issueBadgeText(s([gap()])), "녹음 일부 빠짐 · 네트워크 끊김");
    assert.equal(issueBadgeText(s([gap(), gap("전사 분량 부족"), gap("잡음 큼")])),
      "녹음 일부 빠짐 · 네트워크 끊김 +2");
  });

  it("skips malformed issues", () => {
    const bad = { kind: "audio_gap", label: "  ", detail: "D", ranges: [], fallback: "", outcome: "partial", at: "" };
    assert.equal(issueBadgeText(s([bad])), null);
    assert.equal(recordingIssues(s([bad, gap()])).length, 1);
  });

  it("lists missing time ranges and the outcome", () => {
    assert.equal(issueRangeText(gap()), "00:00:10–00:00:16");
    assert.equal(issueRangeText({ ...gap(), ranges: [] }), "");
    assert.equal(issueGuidance(gap()), "빠진 구간은 회의록에 없습니다.");
    assert.equal(issueGuidance({ ...gap(), outcome: "unresolved" }), "남은 녹음에서 소리를 읽지 못했습니다.");
    assert.equal(issueGuidance({ ...gap(), outcome: "fixed" }), "자동 처리를 마쳤습니다. 녹취에서 이름·수치를 확인해 주세요.");
    assert.equal(issueGuidance({ ...gap(), kind: "transcript_low", outcome: "unresolved" }), "전사 품질이 낮습니다. 운영자에게 문의하세요.");
    assert.equal(issueGuidance({ ...gap(), kind: "language_mismatch", outcome: "unresolved" }), "대화 언어 설정을 확인한 뒤 다시 전사하세요.");
    assert.equal(issueGuidance({ ...gap(), kind: "language_mismatch", outcome: "unresolved" }, true), "대화 언어 설정을 확인한 뒤 다시 전사하세요. 개선되지 않으면 운영자에게 문의하세요.");
    assert.equal(issueDetailText(gap()), "네트워크가 끊겨 10–15번 조각이 서버에 도착하지 않아 빠진 채로 작성합니다. 확인 구간: 00:00:10–00:00:16 대처 기록: 이어보내기 재시도 후 빠진 구간을 제외하고 계속");
    assert.equal(issueDetailText({ ...gap(), ranges: [], fallback: "" }), "네트워크가 끊겨 10–15번 조각이 서버에 도착하지 않아 빠진 채로 작성합니다.");
  });

  it("shows only actionable transcription cases", () => {
    const lang = { kind: "language_mismatch", label: "언어 설정과 다른 말", detail: "설정 한국어, 실제 영어 많음", ranges: [], fallback: "", outcome: "unresolved", at: "" };
    const low = { kind: "transcript_low", label: "전사 분량 부족", detail: "전사된 분량이 적습니다", ranges: [], fallback: "", outcome: "unresolved", at: "" };
    const partial = { ...low, outcome: "partial", fallback: "사용 가능한 내용으로 계속" };
    assert.equal(recordingIssues(s([lang])).length, 1);
    assert.equal(recordingIssues(s([low])).length, 1);
    assert.equal(recordingIssues(s([partial])).length, 1);
    assert.equal(issueBadgeText(s([lang])), "언어 설정과 다른 말");
    assert.equal(issueBadgeText(s([low])), "전사 분량 부족");
  });

  it("merges language and low transcription into one language-first notice", () => {
    const lang = { kind: "language_mismatch", label: "언어 설정과 다른 말", detail: "설정 한국어, 실제 영어 많음", ranges: [], fallback: "", outcome: "unresolved", at: "" };
    const low = { kind: "transcript_low", label: "전사 분량 부족", detail: "전사된 분량이 적습니다", ranges: [], fallback: "", outcome: "unresolved", at: "" };
    assert.deepEqual(recordingIssues(s([lang, low])), [lang]);
    assert.equal(languageCoversLow(s([lang, low])), true);
    assert.equal(languageCoversLow(s([lang])), false);
    assert.equal(languageCoversLow(s([low])), false);
    assert.equal(issueBadgeText(s([lang, low])), "언어 설정과 다른 말");
  });

  it("hides successful cleanup and unknown quality measurements, keeps other warnings", () => {
    const fixedNoise = { kind: "noisy_audio", label: "잡음 큼 → 잡음 줄여 전사함", detail: "말 사이 잡음 높음 — 정리본이 나아 그대로 전사", ranges: [], fallback: "afftdn", outcome: "fixed", at: "" };
    const partialNoise = { ...fixedNoise, outcome: "partial", label: "잡음 큼", fallback: "" };
    const fixedGap = { ...gap(), outcome: "fixed" };
    const unknown = { kind: "mystery", label: "알 수 없음", detail: "측정 없음", ranges: [], fallback: "", outcome: "unresolved", at: "" };
    const noOutcome = { kind: "transcript_low", label: "전사 분량 부족", detail: "전사된 분량이 적습니다", ranges: [], fallback: "", outcome: "", at: "" };
    for (const issue of [fixedNoise, partialNoise, fixedGap, noOutcome]) {
      assert.equal(recordingIssues(s([issue])).length, 0, JSON.stringify(issue));
    }
    assert.equal(recordingIssues(s([unknown])).length, 1);
    assert.equal(issueBadgeText(s([fixedNoise, partialNoise])), null);
    assert.equal(recordingIssues(s([fixedNoise, gap()])).length, 1);
  });

  it("suppresses a stale low warning once the current check is healthy", () => {
    const low = { kind: "transcript_low", label: "전사 분량 부족", detail: "전사된 분량이 적습니다", ranges: [], fallback: "", outcome: "unresolved", at: "" };
    assert.equal(recordingIssues({ session_id: "x", recording_issues: [low], transcript_check: { low: false } } as Session).length, 0);
    assert.equal(recordingIssues({ session_id: "x", recording_issues: [low], transcript_check: { low: true } } as Session).length, 1);
    assert.equal(recordingIssues(s([low])).length, 1);
  });

  it("hides the language warning after usable transcription or minutes", () => {
    const issue = { ...gap("언어 설정과 다른 말"), kind: "language_mismatch", outcome: "unresolved" };
    const meeting = s([issue, gap()]);
    for (const progress of [{ minutes_current_version: 1 }, { transcript_check: { low: false } }]) {
      const completed = { ...meeting, ...progress };
      assert.equal(issueBadgeText(completed), gap().label);
      assert.deepEqual(recordingIssues(completed), [gap()]);
    }
    const needsRetry = { ...s([issue]), review_stage: "transcript_low", minutes_current_version: 1 };
    assert.equal(issueBadgeText(needsRetry), issue.label);
  });
});
