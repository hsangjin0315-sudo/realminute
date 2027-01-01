import assert from "node:assert/strict";
import { test } from "node:test";
import type { Session } from "../../types.ts";
import { recordingFinishReady, recordingSources } from "./recording-finish.ts";

import { renderedRowBadge } from "../past/row-badge.ts";
import { describeSession } from "../../lib/policy.ts";

test("a cancelled writing job and an unconfirmed recorder have separate states", () => {
  const stale = { session_id: "example", status: "recording", review_stage: "cancelled",
    last_chunk_at: "2026-01-01T02:38:15" } as const;
  assert.equal(renderedRowBadge(stale).text, "회의록 작성 취소");
  assert.equal(describeSession(stale), "기기 상태 미확인 · 마지막 음성 수신 02:38");
});

const meeting: Session = {
  session_id: "example-main",
  owner_name: "Example Main",
  status: "recording",
  backup_sources: [
    { session_id: "example-backup", owner_name: "Example Backup", status: "recording" },
    { session_id: "example-prior", status: "completed", upload_complete: true },
  ],
};

const main = { id: meeting.session_id, backup: false, paused: false };
const backup = { id: "example-backup", backup: true, paused: false };

test("the backup device can finish only its own recorder", () => {
  const plan = recordingSources(meeting, backup, "up");
  assert.equal(plan.scope, "backup");
  assert.deepEqual(plan.affected.map((source) => source.id), [backup.id]);
  assert.match(plan.affected[0]?.state ?? "", /이 기기 · 녹음 중/);
  assert.doesNotMatch(plan.others[0]?.state ?? "", /녹음 중/);
  assert.match(plan.others[1]?.state ?? "", /보관 완료/);
});

test("the connected main device provides the whole meeting targets and offline it identifies uncertainty", () => {
  const connected = recordingSources(meeting, main, "up");
  assert.equal(connected.scope, "meeting");
  assert.deepEqual(connected.affected.map((source) => source.id), [main.id, backup.id]);

  const offline = recordingSources(meeting, main, "down");
  assert.equal(offline.scope, "device");
  assert.deepEqual(offline.affected.map((source) => source.id), [main.id]);
  assert.equal(offline.others[0]?.state, "기기 상태 미확인");
});

test("a request, a finished microphone, and verified audio are different facts", () => {
  const marked: Session = {
    ...meeting,
    status: "completed",
    recording_finish_requested: { at: "2026-11-30T01:00:00Z", by: "editor@example.com" },
    recording_finish_pending: false,
    recording_upload_complete: true,
    backup_sources: [{ session_id: backup.id, status: "recording", finish_pending: true, recording_stalled: true }],
  };
  const plan = recordingSources(marked, null, "up");
  assert.equal(plan.pending, true);
  assert.match(plan.sources[0]?.state ?? "", /보관 완료/);
  assert.match(plan.sources[1]?.state ?? "", /연결 확인 필요.*보관 확인 대기/);
  assert.equal(recordingFinishReady(marked), false);

  const stopped: Session = {
    ...marked,
    recording_upload_complete: false,
    backup_sources: [{ session_id: backup.id, status: "completed", upload_complete: true }],
  };
  assert.match(recordingSources(stopped, null, "up").sources[0]?.state ?? "", /종료 · 음성 보관 미확인/);
  assert.equal(recordingFinishReady(stopped), false);
  assert.equal(recordingFinishReady({ ...stopped, recording_upload_complete: true }), true);
});

test("each source reports a confirmed prefix separately from audio still to confirm", () => {
  const marked: Session = {
    ...meeting,
    recording_finish_requested: { at: "2026-11-30T01:00:00Z", by: "editor@example.com" },
    status: "completed",
    recording_finish_pending: false,
    recording_upload_complete: true,
    recording_finish_unverified: true,
    recording_finish_main_unverified: false,
    backup_sources: [{ session_id: backup.id, status: "completed", upload_complete: true, recording_finish_unverified: true }],
  };
  const plan = recordingSources(marked, null, "up");
  assert.equal(plan.partial, true);
  assert.match(plan.sources[0]?.state ?? "", /음성 보관 완료/);
  assert.match(plan.sources[1]?.state ?? "", /확인된 구간 보관 · 나머지 원본 확인 필요/);
  assert.equal(recordingFinishReady(marked), true);
  assert.match(recordingSources({ ...marked, recording_finish_main_unverified: true }, null, "up").sources[0]?.state ?? "", /나머지 원본 확인 필요/);
});
