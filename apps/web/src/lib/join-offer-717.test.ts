import { describe, it } from "node:test";
import assert from "node:assert/strict";
import type { LiveSummary } from "./live-core.ts";
import { deviceMeeting, dockShown, joinDevice, type DeviceFacts } from "../features/note/device.ts";
import { JOIN_REASONS, backupText, dockJoin, recordingStateLabel, clearJoinRefusal, joinBlock, joinOffer, joinReason, joinRefusal, listRecordingText, refuseJoin, standingRefusal, type JoinDevice } from "./recording-join.ts";

const meeting: LiveSummary = {
  session_id: "m1", status: "recording", recording_source: "portal_recording", owner_name: "Example Owner",
};
const idle: JoinDevice = { recordsAny: false, recordsSid: null, link: "up" };

describe("joinOffer: what a recording meeting's note offers the person", () => {
  it("offers 「함께 녹음」 for a portal recording nobody backs up", () => {
    assert.deepEqual(joinOffer(meeting, idle), { kind: "ready" });
  });

  it("offers nothing when no recording is going on", () => {
    assert.deepEqual(joinOffer(undefined, idle), { kind: "hidden" });
    for (const status of ["preparing", "completed", "deleted", "uploaded", null]) {
      assert.deepEqual(joinOffer({ ...meeting, status }, idle), { kind: "hidden" }, String(status));
    }
  });

  it("offers nothing on the meeting this device records, backs up or is finishing", () => {
    const facts: DeviceFacts = { recording: true, recordingSid: "m1", preparedSid: null, backupOf: null, held: null, local: false };
    const own = (f: Partial<DeviceFacts>) => joinOffer(meeting, joinDevice(deviceMeeting({ ...facts, ...f }), "up"));
    assert.deepEqual(own({}), { kind: "hidden" });
    assert.deepEqual(own({ recordingSid: null, backupOf: "m1" }), { kind: "hidden" });
    assert.deepEqual(own({ recordingSid: null, preparedSid: "m1" }), { kind: "hidden" },
      "a cloud recording is known by the meeting it was prepared as until it learns its number");
    assert.deepEqual(own({ recording: false, held: { sid: "m1", backupOf: null, sending: true } }), { kind: "hidden" },
      "after stop, while the server still calls it recording");
    assert.deepEqual(own({ recording: false, recordingSid: null, held: { sid: null, backupOf: "m1", sending: false } }), { kind: "hidden" });
  });
  it("a device still finishing an earlier recording may join another meeting", () => {
    const held = { sid: null, backupOf: null, sending: false };
    for (const f of [{ held, local: true }, { held: { ...held, sid: "old" }, local: false }, { held: { ...held, sid: "old", sending: true }, local: false }]) {
      const d = deviceMeeting({ recording: false, recordingSid: null, preparedSid: null, backupOf: null, ...f });
      assert.deepEqual(joinOffer(meeting, joinDevice(d, "up")), { kind: "ready" }, JSON.stringify(f));
    }
  });
  it("a device that only prepared that meeting may still join it", () => {
    const prepared = deviceMeeting({ recording: false, recordingSid: null, preparedSid: "m1", backupOf: null, held: null, local: false });
    assert.deepEqual(joinOffer(meeting, joinDevice(prepared, "up")), { kind: "ready" });
  });

  it("a remembered sid is not a recording: an idle device may join", () => {
    assert.deepEqual(joinOffer(meeting, idle), { kind: "ready" });
  });

  const blocked: [string, LiveSummary, JoinDevice, string][] = [
    ["a meeting recorded some other way", { ...meeting, recording_source: "browser" }, idle, "not-portal"],
    ["a meeting already sealed by its recorder", { ...meeting, relay_sealed: true }, idle, "sealed"],
    ["a meeting whose backup is taken", { ...meeting, backup_sources: [{ session_id: "b1", status: "recording", owner_name: "Example Peer" }] }, idle, "backup-taken"],
    ["this device recording another meeting", meeting, { ...idle, recordsAny: true, recordsSid: "other" }, "busy"],
    ["this device backing up another meeting", meeting, { ...idle, recordsAny: true, recordsSid: null }, "busy"],
    ["a lost live link", meeting, { ...idle, link: "down" }, "offline"],
    ["an unreachable network", meeting, { ...idle, link: "net" }, "offline"],
  ];
  for (const [name, summary, device, code] of blocked) {
    it(`explains ${name}`, () => {
      assert.deepEqual(joinOffer(summary, device), { kind: "blocked", reason: JOIN_REASONS[code as keyof typeof JOIN_REASONS] });
    });
  }

  it("a finished backup does not hold the place", () => {
    const done = { ...meeting, backup_sources: [{ session_id: "b1", status: "completed", upload_complete: true }] };
    assert.deepEqual(joinOffer(done, idle), { kind: "ready" });
  });

  it("paused and stalled recordings can still be joined", () => {
    assert.deepEqual(joinOffer({ ...meeting, paused: true }, idle), { kind: "ready" });
    assert.deepEqual(joinOffer({ ...meeting, recording_stalled: true }, idle), { kind: "ready" });
  });

  it("the meeting's own reason wins over a device reason", () => {
    const both = joinOffer({ ...meeting, relay_sealed: true }, { ...idle, recordsAny: true, recordsSid: "other" });
    assert.deepEqual(both, { kind: "blocked", reason: JOIN_REASONS.sealed });
  });

  it("a connecting live link is not a reason", () => {
    assert.deepEqual(joinOffer(meeting, { ...idle, link: "connecting" }), { kind: "ready" });
    assert.deepEqual(joinOffer(meeting, { ...idle, link: "poll" }), { kind: "ready" });
  });
});

describe("one table for predicted and refused wording", () => {
  it("every block the server can answer has a Korean line", () => {
    for (const code of ["no-meeting", "not-portal", "ended", "sealed", "backup-taken", "invalid-backup"]) {
      assert.match(joinReason(code), /[가-힣]/, code);
    }
  });
  it("an unknown block keeps the server's own sentence", () => {
    assert.equal(joinReason("something-new", "서버가 한 말"), "서버가 한 말");
    assert.equal(joinReason("something-new"), "");
  });
  it("the client's check gives the server's code for the same summary", () => {
    assert.equal(joinBlock({ ...meeting, status: "completed" }), "ended");
    assert.equal(joinBlock({ ...meeting, recording_source: "upload" }), "not-portal");
    assert.equal(joinBlock({ ...meeting, relay_sealed: true }), "sealed");
    assert.equal(joinBlock({ ...meeting, backup_sources: [{ session_id: "b", status: "recording" }] }), "backup-taken");
    assert.equal(joinBlock(meeting), null);
  });
  it("the taken line says it once: the header's backup line already names who", () => {
    const taken = [{ session_id: "b1", status: "recording", owner_name: "Example Peer" }];
    assert.match(backupText(taken), /Example Peer/);
    assert.doesNotMatch(JOIN_REASONS["backup-taken"], /Example Peer|님/);
  });
});

describe("the list row names both recorders in one short line", () => {
  const taken = { ...meeting, backup_sources: [{ session_id: "b1", status: "recording", owner_name: "Example Peer" }] };
  it("adds the device that records along", () => {
    assert.equal(listRecordingText(meeting), "녹음 중 · Example Owner");
    assert.equal(listRecordingText(taken), "녹음 중 · Example Owner · 함께 Example Peer");
    assert.equal(listRecordingText({ ...taken, backup_sources: [{ session_id: "b1", status: "recording" }] }), "녹음 중 · Example Owner · 함께 다른 기기");
  });
  it("ignores a backup that is no longer recording, and says nothing for a settled meeting", () => {
    assert.equal(listRecordingText({ ...meeting, backup_sources: [{ session_id: "b1", status: "completed", owner_name: "Example Peer" }] }), "녹음 중 · Example Owner");
    assert.equal(listRecordingText({ ...taken, status: "completed" }), "");
    assert.equal(listRecordingText(undefined), "");
  });
});

describe("a refusal stands only while what it was decided on stands", () => {
  const refusal = (against: LiveSummary | undefined) => {
    refuseJoin("m1", JOIN_REASONS["backup-taken"], false, against);
    return joinRefusal.get();
  };
  it("shows while that row is the live row, for that meeting only", () => {
    assert.equal(standingRefusal(refusal(meeting), "m1", meeting)?.reason, JOIN_REASONS["backup-taken"]);
    assert.equal(standingRefusal(refusal(meeting), "m2", meeting), null);
    assert.equal(standingRefusal(refusal(undefined), "m1", undefined)?.sid, "m1");
  });
  it("stays through live updates that do not change whether the meeting can be joined", () => {
    assert.equal(standingRefusal(refusal(meeting), "m1", { ...meeting, note_revision: "r2" })?.reason, JOIN_REASONS["backup-taken"]);
  });
  it("goes away when the meeting's join state changes, so the offer can return", () => {
    const taken = { ...meeting, backup_sources: [{ session_id: "b1", status: "recording" }] };
    const freed = { ...meeting, backup_sources: [{ session_id: "b1", status: "completed" }] };
    assert.equal(standingRefusal(refusal(taken), "m1", freed), null);
    assert.deepEqual(joinOffer(freed, idle), { kind: "ready" });
  });
  it("an empty refusal never stands", () => {
    clearJoinRefusal();
    assert.equal(standingRefusal(joinRefusal.get(), "", undefined), null);
  });
});

describe("the dock's big button joins the meeting on screen", () => {
  const join = (row: LiveSummary | undefined, device: JoinDevice = idle, refusal: { again: boolean } | null = null) => dockJoin(row, device, refusal);
  it("joins a recording another device makes, and says who and what will happen", () => {
    assert.deepEqual(join(meeting), { sid: "m1", status: "Example Owner님이 녹음 중 · 함께 녹음할 수 있습니다" });
    assert.equal(join({ ...meeting, owner_name: "  " })?.status, "다른 기기에서 녹음 중 · 함께 녹음할 수 있습니다");
  });
  it("stays the ordinary recorder whenever the offer is not ready", () => {
    assert.equal(join(undefined), null);
    assert.equal(join({ ...meeting, status: "completed" }), null);
    assert.equal(join({ ...meeting, relay_sealed: true }), null);
    assert.equal(join(meeting, { ...idle, recordsAny: true, recordsSid: "other" }), null);
    assert.equal(join(meeting, { ...idle, link: "down" }), null);
    assert.equal(join(meeting, { recordsAny: true, recordsSid: "m1", link: "up" }), null);
  });
  it("a standing refusal hides it unless the person may try again", () => {
    assert.equal(join(meeting, idle, { again: false }), null);
    assert.equal(join(meeting, idle, { again: true })?.sid, "m1");
  });
  it("the dock is shown for a joinable meeting on another device's recording", () => {
    const none = deviceMeeting({ recording: false, recordingSid: null, preparedSid: null, backupOf: null, held: null, local: false });
    assert.equal(dockShown(none, { kind: "meeting", sid: "m1" }), false);
    assert.equal(dockShown(none, { kind: "meeting", sid: "m1" }, true), true);
  });
});

describe("the recording label tells whose recording this device records along with", () => {
  it("is plain for a recording of its own", () => {
    assert.equal(recordingStateLabel({ paused: false, backupOf: null }), "녹음 중");
    assert.equal(recordingStateLabel({ paused: true, backupOf: null }), "일시정지 중");
  });
  it("names the recorder of the meeting being backed up", () => {
    assert.equal(recordingStateLabel({ paused: false, backupOf: "m1", ownerName: "Example Owner" }), "함께 녹음 중 · Example Owner의 녹음");
  });
  it("falls back to no name, and stays paused when paused", () => {
    assert.equal(recordingStateLabel({ paused: false, backupOf: "m1" }), "함께 녹음 중");
    assert.equal(recordingStateLabel({ paused: false, backupOf: "m1", ownerName: " " }), "함께 녹음 중");
    assert.equal(recordingStateLabel({ paused: true, backupOf: "m1", ownerName: "Example Owner" }), "일시정지 중");
  });
});
