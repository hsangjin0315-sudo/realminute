import { describe, it } from "node:test";
import assert from "node:assert/strict";
import type { Session } from "../../types.ts";
import { backupCoverageText, backupMissedRemainingSilence } from "./backup-coverage.ts";

const BACKUP = "synthetic-backup";

function meeting(backup: { at: string; seconds?: number }, extra: Partial<Session> = {}): Session {
  return {
    session_id: "synthetic-meeting", status: "completed", duration_seconds: 12_900, paused_total_sec: 600,
    recording_started_at: "2026-10-23T10:00:00+09:00",
    backup_sources: [{ session_id: BACKUP, upload_complete: true, recording_started_at: backup.at, received_chunks: backup.seconds }],
    ...extra,
  } as Session;
}

describe("what a backup recording covers", () => {
  it("says a backup started at the very end heard almost nothing of the meeting", () => {
    const s = meeting({ at: "2026-10-23T13:44:40+09:00", seconds: 0.8 });
    assert.equal(backupCoverageText(s, BACKUP), "본 녹음 3시간 35분 중 1초 미만만 녹음");
  });
  it("counts only the part that overlaps the main recording", () => {
    const s = meeting({ at: "2026-10-23T13:15:00+09:00", seconds: 3_600 });
    assert.equal(backupCoverageText(s, BACKUP), "본 녹음 3시간 35분 중 30분 0초만 녹음");
  });
  it("adds nothing for a backup that ran alongside the whole recording", () => {
    const s = meeting({ at: "2026-10-23T10:00:20+09:00", seconds: 13_500 });
    assert.equal(backupCoverageText(s, BACKUP), "");
  });
  it("uses the merged length for a meeting saved before backups carried one", () => {
    const s = meeting({ at: "2026-10-23T13:44:40+09:00" }, { merge_info: { sources: [{ label: BACKUP, duration_sec: 0.8 }] } });
    assert.match(backupCoverageText(s, BACKUP), /1초 미만만 녹음/);
  });
  it("forgives the little a counted backup of a long meeting reads short", () => {
    assert.equal(backupCoverageText(meeting({ at: "2026-10-23T10:00:00+09:00", seconds: 12_640 }), BACKUP), "");
  });
  it("prefers the measured length of the merge over the counted one", () => {
    const s = meeting({ at: "2026-10-23T10:00:00+09:00", seconds: 12_900 }, { merge_info: { sources: [{ label: BACKUP, duration_sec: 0 }] } });
    assert.match(backupCoverageText(s, BACKUP), /1초 미만만 녹음/);
    assert.equal(backupMissedRemainingSilence(s), true);
    assert.equal(backupMissedRemainingSilence(meeting({ at: "2026-10-23T10:00:00+09:00" })), false);
  });
  it("says nothing while the backup still has audio to send", () => {
    const s = meeting({ at: "2026-10-23T13:44:40+09:00", seconds: 1 });
    s.backup_sources![0].upload_complete = false;
    assert.equal(backupCoverageText(s, BACKUP), "");
  });
  it("says nothing while the length is unknown or the meeting is still recording", () => {
    assert.equal(backupCoverageText(meeting({ at: "2026-10-23T10:00:00+09:00" }), BACKUP), "");
    assert.equal(backupCoverageText(meeting({ at: "2026-10-23T13:44:40+09:00", seconds: 1 }, { status: "recording" }), BACKUP), "");
  });
});
