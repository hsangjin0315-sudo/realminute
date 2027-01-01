import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { recordingSources } from "./recording-finish.ts";
import { join } from "node:path";

const controls = readFileSync(join(import.meta.dirname, "DeviceControls.tsx"), "utf8");
const dock = readFileSync(join(import.meta.dirname, "RecorderDock.tsx"), "utf8");
const list = readFileSync(join(import.meta.dirname, "..", "past", "MeetingList.tsx"), "utf8");
const header = readFileSync(join(import.meta.dirname, "..", "past", "DetailHeader.tsx"), "utf8");

describe("recording finish scope and discard confirmation", () => {
  it("the primary recorder targets both sources while the backup targets its own audio", () => {
    const meeting = { session_id: "primary", status: "recording", backup_sources: [
      { session_id: "spare", status: "recording" },
    ] };
    const own = (id: string, backup: boolean) => ({ id, backup, paused: false });
    assert.deepEqual(recordingSources(meeting, own("primary", false), "up").affected.map(s => s.id), ["primary", "spare"]);
    assert.deepEqual(recordingSources(meeting, own("spare", true), "up").affected.map(s => s.id), ["spare"]);
  });

  it("the confirm sheet uses the 「취소」 wording and keeps the same action", () => {
    assert.ok(controls.includes("녹음을 취소할까요?"), "confirm title follows 취소");
    assert.ok(
      controls.includes("녹음을 멈추고 이 회의를 휴지통으로 옮깁니다. 30일 안에 복원할 수 있습니다."),
      "trash description stays",
    );
    assert.ok(controls.includes("녹음 취소"), "confirm button follows 취소");
    assert.ok(controls.includes("void cancelRecording()"), "confirm keeps the cancelRecording action");
    assert.ok(!controls.includes("녹음을 멈추고 삭제할까요?"), "old title is gone");
    assert.ok(!controls.includes("녹음 멈추고 삭제"), "old button wording is gone");
    assert.ok(controls.includes("예비 녹음을 취소할까요?"), "backup title keeps its meaning");
  });

  it("the local and meeting headers use the same direct cancel button", () => {
    for (const [name, src] of [["MeetingList", list], ["DetailHeader", header]] as const) {
      assert.ok(src.includes("<RecordingCancelButton"), `${name} renders the common recording cancel button`);
      assert.ok(!src.includes("녹음 멈추고 삭제"), `${name} drops the old menu name`);
    }
  });

  it("the dock has no trash button left", () => {
    assert.ok(!dock.includes("Trash2"), "no trash icon in the dock");
    assert.ok(!dock.includes("녹음 취소하기"), "old dock label is gone");
    assert.ok(!dock.includes("onCancel"), "dock no longer wires a cancel action");
  });
});
