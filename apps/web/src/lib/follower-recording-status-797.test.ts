import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { canFinalizeReceived, recordingElapsedSec } from "./policy.ts";
import {
  deviceMeeting,
  dockShown,
  isFollowerRecording,
  type DeviceFacts,
  type DeviceMeeting,
  type NoteView,
} from "../features/note/device.ts";
import type { Session } from "../types.ts";

const T0 = Date.parse("2026-10-26T12:00:00+09:00");
const iso = (ms: number) => new Date(ms).toISOString();
const session = (extra: Partial<Session>): Session => ({ session_id: "m", ...extra }) as Session;
const none: DeviceFacts = { recording: false, recordingSid: null, preparedSid: null, backupOf: null, held: null, local: false };
const at = (patch: Partial<DeviceFacts>): DeviceMeeting => deviceMeeting({ ...none, ...patch });
const meeting = (sid: string): NoteView => ({ kind: "meeting", sid });
const recording = (extra: Partial<Session> = {}) =>
  session({ status: "recording", recording_started_at: iso(T0), ...extra });

describe("recordingElapsedSec counts recorded audio, never wall clock", () => {
  it("freezes at the pause moment when opened during a pause", () => {
    assert.equal(
      recordingElapsedSec(iso(T0), T0 + 180_000, { paused: true, paused_since: iso(T0 + 60_000) }),
      60,
    );
  });

  it("keeps finished pauses excluded after a resume", () => {
    assert.equal(
      recordingElapsedSec(iso(T0), T0 + 300_000, { paused: false, paused_total_sec: 120 }),
      180,
    );
  });

  it("adds the running pause to the finished total", () => {
    assert.equal(
      recordingElapsedSec(iso(T0), T0 + 300_000,
        { paused: true, paused_since: iso(T0 + 180_000), paused_total_sec: 120 }),
      60,
    );
  });

  it("falls back to the viewer clock only without pause data", () => {
    assert.equal(
      recordingElapsedSec(iso(T0), T0 + 300_000, { paused: true, paused_since: "not-a-date", paused_total_sec: 120 }),
      180,
    );
    assert.equal(recordingElapsedSec(iso(T0), T0 + 300_000, { paused_total_sec: NaN }), 300);
    assert.equal(recordingElapsedSec(iso(T0), T0 + 300_000, { paused_total_sec: -5 }), 300);
  });
});

describe("isFollowerRecording tells a passive follower from the recording device", () => {
  it("is true for a connected follower with a join offer, false for the recorder", () => {
    const row = recording();
    assert.equal(isFollowerRecording(at({}), row), true);
    assert.equal(isFollowerRecording(at({ recording: true, recordingSid: "m" }), row), false);
  });

  it("is true when this device records another meeting, false for backups and finished views", () => {
    assert.equal(isFollowerRecording(at({ recording: true, recordingSid: "other" }), recording()), true);
    assert.equal(isFollowerRecording(at({ recording: true, backupOf: "m" }), recording()), false);
    assert.equal(isFollowerRecording(at({}), session({ status: "completed" })), false);
    assert.equal(isFollowerRecording(at({}), null), false);
  });

  it("the assembled NoteScreen path keeps the status next to the join dock", () => {
    const follower = at({});
    const recorder = at({ recording: true, recordingSid: "m" });
    assert.equal(dockShown(follower, meeting("m"), true), true);
    assert.equal(isFollowerRecording(follower, recording()), true);
    assert.equal(dockShown(recorder, meeting("m"), true), true);
    assert.equal(isFollowerRecording(recorder, recording()), false);
  });
});

describe("completed-session recovery stays available without a recorder", () => {
  it("a returning device with no active recorder still gets the recovery action", () => {
    assert.equal(
      canFinalizeReceived(session({ status: "completed", finalize_received_open: true })),
      true,
    );
  });
});
