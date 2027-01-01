import assert from "node:assert/strict";
import { describe, it } from "node:test";
import type { LiveSummary } from "./live-core.ts";
import { joinRowLabel, joinRowLabels } from "./recording-join.ts";

const untitled = (session_id: string, patch: Partial<LiveSummary> = {}): LiveSummary => ({
  session_id, status: "recording", recording_source: "portal_recording",
  title: "", meeting_date: "2026-11-05", ...patch,
});

describe("join dialog rows tell untitled recordings apart", () => {
  it("keeps the title when the meeting has one", () => {
    assert.equal(joinRowLabel({ ...untitled("20261105_103022_Sync"), title: "Demo sync" }), "Demo sync");
    assert.equal(joinRowLabel({ ...untitled("20261105_103022_Sync"), title: "Demo sync", owner_name: "Kim Demo" }),
      "Demo sync · 녹음: Kim Demo");
  });

  it("shows the date and start time instead of the bare fallback", () => {
    assert.match(joinRowLabel(untitled("20261105_103022_a")), /11월 5일.*10:30.*녹음 중인 회의/);
  });

  it("names the recorder when known", () => {
    assert.match(joinRowLabel(untitled("20261105_103022_a", { owner_name: "Kim Demo" })), /녹음: Kim Demo/);
  });

  it("gives two untitled recordings different rows", () => {
    const labels = joinRowLabels([untitled("20261105_103022_a"), untitled("20261105_103105_b")]);
    assert.equal(new Set(labels).size, 2);
  });

  it("tells apart recordings started in the same minute", () => {
    const labels = joinRowLabels([untitled("20261105_103022_a"), untitled("20261105_103047_b")]);
    assert.equal(new Set(labels).size, 2);
    assert.ok(labels[0].includes("10:30:22") && labels[1].includes("10:30:47"));
  });

  it("tells apart recordings started in the same second", () => {
    const labels = joinRowLabels([untitled("20261105_103022_a"), untitled("20261105_103022_a-1")]);
    assert.equal(new Set(labels).size, 2);
  });
});
