import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { clockRange, formatMeetingWhen } from "./when-format.ts";

const now = new Date("2026-10-18T00:00:00Z");

describe("formatMeetingWhen", () => {
  it("formats date, weekday and time in the meeting time zone", () => {
    assert.equal(formatMeetingWhen({ meetingDate: "2026-09-30", startedAt: "2026-09-30T14:00:00+09:00", timeZone: "Asia/Seoul" }, now), "9월 30일 (수) 14:00");
    // the same instant in another zone shows that zone's clock, not the browser's
    assert.equal(formatMeetingWhen({ meetingDate: "2026-09-30", startedAt: "2026-09-30T14:00:00+09:00", timeZone: "Asia/Tashkent" }, now), "9월 30일 (수) 10:00");
  });
  it("shows only the date when there is no usable start time", () => {
    assert.equal(formatMeetingWhen({ meetingDate: "2026-09-30" }, now), "9월 30일 (수)");
    assert.equal(formatMeetingWhen({ meetingDate: "2026-09-30", startedAt: "not a time" }, now), "9월 30일 (수)");
    assert.equal(formatMeetingWhen({ meetingDate: "2026-09-30", startedAt: "2026-09-30T14:00:00", timeZone: "Asia/Seoul" }, now), "9월 30일 (수)");
  });
  it("adds the year for other years and returns empty for bad dates", () => {
    assert.equal(formatMeetingWhen({ meetingDate: "2025-01-05" }, now), "2025년 1월 5일 (일)");
    assert.equal(formatMeetingWhen({ meetingDate: "" }, now), "");
    assert.equal(formatMeetingWhen({ meetingDate: "2026-02-31" }, now), "");
    assert.equal(formatMeetingWhen({}, now), "");
  });
});

describe("clockRange", () => {
  it("gives start and end clock times in the meeting time zone", () => {
    assert.deepEqual(clockRange("2026-09-30T14:00:00+09:00", 3600, "Asia/Seoul"), { start: "14:00", end: "15:00" });
    assert.deepEqual(clockRange("2026-09-30T14:00:00+09:00", 0, "Asia/Seoul"), { start: "14:00", end: "" });
    assert.deepEqual(clockRange(undefined, 3600, "Asia/Seoul"), { start: "", end: "" });
  });
});
