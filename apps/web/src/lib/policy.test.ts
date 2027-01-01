// 순수 함수 시험(node --test). 옛 portal/tests/test_meetings_policy.js를 이어받는다.
import assert from "node:assert/strict";
import { test } from "node:test";
import { fmtElapsed, fmtKoDuration, fmtShort, fmtTimer, versionLabel, zonedIso } from "./format.ts";
import { TERMINAL_STAGES, WORKING_STAGES, badgeOf, bucketOf, describeSession, formatSessionWhen, isStalled, sessionOwnerShort, sessionParticipants, workInfo, workTitle } from "./policy.ts";

test("회의일과 생성일 대체 표기는 같은 날짜 형식을 쓰고 시간의 출처를 보존한다", () => {
  const now = new Date(2026, 10, 30);
  const legacy = {
    session_id: "example-legacy",
    created_at: "2026-09-14T17:00:00+09:00",
    recording_started_at: "2026-09-16T09:00:00Z",
    time_zone: "Asia/Seoul",
  };
  assert.equal(formatSessionWhen(legacy, now), "9월 14일 (월) (생성일 기준)");
  assert.equal(formatSessionWhen({ ...legacy, meeting_date: "2026-09-16" }, now), "9월 16일 (수) 18:00");
  assert.equal(formatSessionWhen({ session_id: "example-empty" }, now), "");
});

test("bucketOf: 서버가 준 status_bucket을 그대로, 휴지통은 deleted", () => {
  assert.equal(bucketOf({ session_id: "a", status_bucket: "awaiting" }), "awaiting");
  assert.equal(bucketOf({ session_id: "a", status: "deleted" }), "deleted");
  assert.equal(bucketOf({ session_id: "a" }), "active");
});

test("describeSession: 짧은 녹음 기준은 서버 값(short_confirm_sec)을 따른다", () => {
  const s = { session_id: "a", status: "completed", duration_seconds: 45 };
  assert.equal(describeSession(s, 60), "녹음만 보관 · 0:45");
  assert.equal(describeSession(s, 30), "녹음 완료");
  assert.equal(describeSession({ session_id: "a", minutes_current_version: 3 }), "작성 완료 (판본 v3)");
});

test("describeSession·isStalled: 끊긴 녹음은 녹음 중과 구분해 보인다", () => {
  const live = { session_id: "a", status: "recording", recording_stalled: false, audio_silence_sec: 1 };
  const stalled = { session_id: "a", status: "recording", recording_stalled: true, audio_silence_sec: 185 };
  assert.equal(describeSession(live), "녹음 중");
  assert.equal(describeSession(stalled), "녹음 업로드 끊김 · 3분 5초째");
  assert.equal(isStalled(live), false);
  assert.equal(isStalled(stalled), true);
  assert.equal(isStalled({ ...stalled, status: "completed" }), false);
});

test("describeSession: 클라우드 녹음은 늦게 도착해도 끊김이 아니라 지연으로 보인다", () => {
  const late = { session_id: "a", status: "recording", recording_stalled: false, recording_relay: "cloud", audio_silence_sec: 185 };
  assert.equal(describeSession(late), "녹음 중 · 서버 도착 3분 5초 늦음");
  assert.equal(describeSession({ ...late, audio_silence_sec: 20 }), "녹음 중");
  assert.equal(isStalled(late), false);
});

test("describeSession: 클라우드 녹음이 서버로 옮겨지는 중이면 그 사실과 남은 분량을 보인다", () => {
  const rec = { session_id: "a", status: "recording", recording_relay: "cloud" };
  assert.equal(describeSession({ ...rec, relay_sealed: true, relay_behind_parts: 130 }), "마치는 중 · 서버로 옮기는 중 (약 3분 분량 남음)");
  assert.equal(describeSession({ ...rec, relay_sealed: true, relay_behind_parts: 0 }), "마치는 중 · 서버로 옮기는 중");
  assert.equal(describeSession({ ...rec, relay_sealed: true }), "마치는 중 · 서버로 옮기는 중");
  assert.equal(describeSession({ ...rec, relay_behind_parts: 60 }), "녹음 중 · 서버로 옮기는 중 (약 1분 분량 밀림)");
  assert.equal(describeSession({ ...rec, relay_behind_parts: 59 }), "녹음 중");
  assert.equal(describeSession({ ...rec, relay_sealed: true, relay_behind_parts: 90, status: "completed", duration_seconds: 600 }), "녹음 완료");
});

test("sessionOwnerShort: 표시 이름만, 계정은 내지 않고, 올린 파일은 '올림'", () => {
  assert.equal(sessionOwnerShort({ session_id: "a", owner: "seojin@example.com", owner_name: "육서진" }), "육서진");
  assert.equal(sessionOwnerShort({ session_id: "a", owner: "seojin@example.com", recording_source: "upload" }), "");
  assert.equal(sessionOwnerShort({ session_id: "a", owner: "seojin@example.com", owner_name: "육서진", recording_source: "upload" }), "올림 육서진");
  assert.equal(sessionOwnerShort({ session_id: "a" }), "");
});

test("describeSession: 정보가 손상된 회의는 다른 상태보다 손상을 먼저 알린다", () => {
  const s = { session_id: "a", status: "damaged", metadata_damaged: true, status_bucket: "failed" as const };
  assert.equal(describeSession(s), "정보 손상 · 복구 필요");
  assert.equal(bucketOf(s), "failed");
});

test("sessionParticipants: 비어 있거나 null인 항목을 건너뛴다", () => {
  const s = { session_id: "a", index: { participants: [{ org: "A" }, null as never, { org: "" }, { org: "B" }] } };
  assert.equal(sessionParticipants(s), "A, B");
});

test("시간 표기와 시간대 오프셋", () => {
  assert.equal(fmtTimer(3725), "01:02:05");
  assert.equal(fmtShort(65), "1:05");
  assert.equal(zonedIso(Date.UTC(2026, 8, 21, 0, 30), "Asia/Ulaanbaatar"), "2026-09-21T08:30:00+08:00");
});

test("versionLabel: 현재·제출용·검토 꼬리표", () => {
  const label = versionLabel({ version: 2, files: [{ name: "x.md", kind: "external" }], trace: { review: { of_version: 1 } } }, 2);
  assert.match(label, /^판본 v2/);
  assert.match(label, / · 현재 · 제출용 포함 · 검토\(v1→v2\)$/);
});

test("describeSession: 전사 분량 미달로 멈춘 회의는 확인 필요로 보인다", () => {
  assert.equal(describeSession({ session_id: "s", review_stage: "transcript_low" }), "전사 분량 확인 필요");
  assert.equal(
    describeSession({ session_id: "s", review_stage: "transcript_low", minutes_current_version: 2 }),
    "전사 분량 확인 필요 (기존 판본 v2 보존)",
  );
});

test("fmtElapsed: 한 시간 안은 m:ss, 넘으면 h:mm:ss", () => {
  assert.equal(fmtElapsed(75), "1:15");
  assert.equal(fmtElapsed(3599), "59:59");
  assert.equal(fmtElapsed(3725), "1:02:05");
});

test("workInfo: 경과 시간은 서버 시각끼리의 차이로 센다(기기 시계와 무관)", () => {
  const job = {
    created_at: "2026-10-06T15:52:35.462954",
    stages: [{ stage: "queued", at: "2026-10-06T15:52:35.462954" }, { stage: "running", at: "2026-10-06T15:52:36.1" }],
    result: { transcribe_progress: { done: 3, total: 7 }, progress_text: "구간 3" },
  };
  const info = workInfo(job, "2026-10-06T16:02:35.462954", 1_000_000_000);
  assert.equal(info.startedAt, 1_000_000_000 - 600_000);
  assert.equal(info.kind, "new");
  assert.deepEqual(info.progress, { done: 3, total: 7 });
  assert.equal(info.text, "구간 3");
});

test("workInfo: 답변 뒤 재개는 재개 시각부터, 수정 요청은 revise", () => {
  const job = {
    created_at: "2026-10-06T16:34:54",
    stages: [
      { stage: "queued", at: "2026-10-06T16:34:54" },
      { stage: "awaiting_answer", at: "2026-10-06T16:55:34" },
      { stage: "authoring", at: "2026-10-06T17:19:51" },
    ],
  };
  const info = workInfo(job, "2026-10-06T17:20:51", 5_000_000);
  assert.equal(info.kind, "answer");
  assert.equal(info.startedAt, 5_000_000 - 60_000);
  assert.equal(workInfo({ request: { kind: "revise" }, stages: [] }, undefined, 0).kind, "revise");
  // 아직 답변 대기면 시작 시각이 없다.
  assert.equal(workInfo({ stages: [{ stage: "queued", at: "2026-10-06T16:34:54" }, { stage: "awaiting_answer", at: "2026-10-06T16:55:34" }] }, undefined, 0).startedAt, null);
});

test("workTitle: 회의록 유무와 종류로 고른다", () => {
  assert.equal(workTitle("new", false), "회의록을 만드는 중입니다");
  assert.equal(workTitle("answer", true), "답변을 반영해 회의록을 고치는 중입니다");
  assert.equal(workTitle("revise", true), "수정 요청을 반영하는 중입니다");
});

test("badgeOf: 끝난 녹음만 세션은 중립 '녹음만' 배지, 그 외는 버킷 그대로", () => {
  const audioOnly = {
    session_id: "a", status: "completed", status_bucket: "active" as const,
    review_stage: "idle" as const, transcribe_status: "idle", minutes_current_version: null,
  };
  assert.deepEqual(badgeOf(audioOnly), { text: "녹음만", tone: "neutral" });
  // review_stage가 없어도(서버 생략) 녹음만으로 본다.
  assert.deepEqual(
    badgeOf({ session_id: "a", status: "completed", status_bucket: "active" as const }),
    { text: "녹음만", tone: "neutral" },
  );
  // 일하는 중이면 기존 버킷 배지를 그대로 쓴다.
  assert.deepEqual(
    badgeOf({ ...audioOnly, transcribe_status: "transcribing" }),
    { text: "진행 중", tone: "progress" },
  );
  assert.deepEqual(
    badgeOf({ ...audioOnly, transcribe_status: "failed" }),
    { text: "진행 중", tone: "progress" },
  );
  assert.deepEqual(
    badgeOf({ ...audioOnly, review_stage: "review_pending" as const }),
    { text: "진행 중", tone: "progress" },
  );
  assert.deepEqual(
    badgeOf({ ...audioOnly, minutes_current_version: 2 }),
    { text: "진행 중", tone: "progress" },
  );
  assert.deepEqual(
    badgeOf({ session_id: "a", status: "recording", status_bucket: "active" as const }),
    { text: "진행 중", tone: "progress" },
  );
  // 버킷 판정·문구는 그대로 둔다.
  assert.equal(bucketOf(audioOnly), "active");
});

test("describeSession: 알 수 없는 버킷도 영문 코드 없이 한국어로 보인다", () => {
  const text = describeSession({ session_id: "s", status: "active", status_bucket: "mystery_bucket" });
  assert.equal(text, "상태 확인 필요");
  assert.ok(!/[A-Za-z_]/.test(text));
  assert.ok(!text.includes("("));
  assert.ok(!text.includes("mystery_bucket"));
});

test("fmtKoDuration: 문장 속 길이", () => {
  assert.equal(fmtKoDuration(34), "34초");
  assert.equal(fmtKoDuration(754), "12분 34초");
  assert.equal(fmtKoDuration(3725), "1시간 2분");
});


test("transcribed is an intermediate authoring stage, never a terminal job", () => {
  assert.equal(TERMINAL_STAGES.has("transcribed"), false);
  assert.equal(WORKING_STAGES.has("transcribed"), true);
});
