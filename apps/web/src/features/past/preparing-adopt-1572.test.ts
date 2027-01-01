import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { idlePreparingOffer } from "./preparing-adopt.ts";
import type { Session } from "../../types.ts";
import type { DeviceMeeting } from "../note/device.ts";

function meeting(sid: string, status: string): Session {
  return { session_id: sid, title: `회의 ${sid}`, status, status_bucket: "active" };
}

const idle: DeviceMeeting = { at: "none" };

describe("idle preparing meeting opened on a device that did not prepare it", () => {
  it("offers the meeting so the dock can arm for it", () => {
    assert.equal(idlePreparingOffer(meeting("example-preparing", "preparing"), idle, false), "example-preparing");
  });

  it("offers nothing once the dock is armed", () => {
    assert.equal(idlePreparingOffer(meeting("example-preparing", "preparing"), idle, true), null);
  });

  it("offers nothing when this device already holds other work", () => {
    const prepared: DeviceMeeting = { at: "meeting", sid: "example-preparing", phase: "preparing", backupOf: null };
    assert.equal(idlePreparingOffer(meeting("example-preparing", "preparing"), prepared, false), null);
    const recording: DeviceMeeting = { at: "meeting", sid: "example-other", phase: "recording", backupOf: null };
    assert.equal(idlePreparingOffer(meeting("example-preparing", "preparing"), recording, false), null);
    const local: DeviceMeeting = { at: "local", phase: "preparing" };
    assert.equal(idlePreparingOffer(meeting("example-preparing", "preparing"), local, false), null);
  });

  it("offers nothing for meetings that already show work", () => {
    assert.equal(idlePreparingOffer(meeting("example-recording", "recording"), idle, false), null);
    assert.equal(
      idlePreparingOffer({ ...meeting("example-done", "completed"), minutes_current_version: 1 }, idle, false),
      null,
    );
  });

  it("offers nothing without a meeting", () => {
    assert.equal(idlePreparingOffer(null, idle, false), null);
  });
});
