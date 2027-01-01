import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { buildInfoPayload, infoDirty, latestChangeByRow, type InfoDraft } from "./info-adapter.ts";
import { buildChangedInfoPayload, infoDraftFrom, savedInfoDraft } from "./info-adapter.ts";

const base: InfoDraft = {
  title: "데모 회의", date: "2026-09-30", timeStart: "14:00", timeEnd: "15:00", venue: "3층",
  participantsText: "가: 나", agenda: "", projectValue: "p1", projectEtc: "",
};
const options = [{ id: "p1", label: "데모 사업" }] as { id: string; label: string }[];

describe("info edit adapter", () => {
  it("keeps canonical saved times, including an explicit empty time, ahead of recording evidence", () => {
    const note = { title: "Demo", projectValue: "", projectEtc: "", venue: "", agenda: "",
      meetingPurpose: "auto", authorModel: "spark", participantsStatus: "", participantsText: "" };
    const session = { session_id: "demo-info", recording_started_at: "2026-10-01T09:00:00+09:00",
      time_zone: "Asia/Seoul", duration_seconds: 3600 };
    for (const [meeting_time, start, end] of [["14:00~15:30", "14:00", "15:30"], ["", "", ""]]) {
      const d = infoDraftFrom({ ...session, meeting_time }, note);
      assert.deepEqual([d.timeStart, d.timeEnd], [start, end]);
    }
    const payload = { title: "Demo current", meeting_date: "2026-10-01", meeting_time: "14:00~",
      venue: "Demo room", participants_text: "Demo group: Editor", agenda: "Demo agenda", project: "Demo project" };
    assert.deepEqual(buildInfoPayload(savedInfoDraft(payload)!, []), payload);
    assert.equal(savedInfoDraft({ title: "Incomplete" }), null);
  });
  it("builds the info object of the combined save request", () => {
    assert.deepEqual(buildInfoPayload(base, options as never), {
      title: "데모 회의", meeting_date: "2026-09-30", meeting_time: "14:00~15:00", venue: "3층",
      participants_text: "가: 나", agenda: "", project: "데모 사업",
    });
    assert.equal(buildInfoPayload({ ...base, timeEnd: "" }, options as never).meeting_time, "14:00~");
    assert.equal(buildInfoPayload({ ...base, timeStart: "", timeEnd: "15:00" }, options as never).meeting_time, "");
    assert.equal(buildInfoPayload({ ...base, projectValue: "__etc__", projectEtc: " 직접 쓴 사업 " }, options as never).project, "직접 쓴 사업");
    assert.equal(buildInfoPayload({ ...base, projectValue: "" }, options as never).project, "");
  });
  it("tells whether the info rows changed", () => {
    assert.equal(infoDirty(base, { ...base }), false);
    assert.equal(infoDirty(base, { ...base, venue: " 3층 " }), false);
    assert.equal(infoDirty({ ...base, agenda: "새 안건" }, base), true);
    assert.equal(infoDirty(null, base), false);
  });
  it("sends only changed fields, preserving peer info and allowing explicit clears", () => {
    assert.deepEqual(buildChangedInfoPayload({ ...base, venue: "", timeEnd: "16:00" }, base, options),
      { meeting_time: "14:00~16:00", venue: "" });
    assert.deepEqual(buildChangedInfoPayload({ ...base, projectValue: "__etc__", projectEtc: "Demo retained project" }, base, options),
      { project: "Demo retained project" });
  });
  it("picks the latest AI change per row and ignores others", () => {
    const by = latestChangeByRow([
      { id: "a", field: "venue", before: "x", after: "y", by: "ai", version: 1, state: "applied" },
      { id: "b", field: "venue", before: "y", after: "z", by: "ai", version: 2, state: "undone" },
      { id: "c", field: "meeting_time", before: "", after: "14:00~", by: "ai", version: 2, state: "applied" },
      { id: "d", field: "agenda", before: "", after: "q", by: "user", version: 3, state: "applied" },
      { id: "e", field: "unknown", before: "", after: "q", by: "ai", version: 3, state: "applied" },
    ]);
    assert.equal(by.venue?.id, "b");
    assert.equal(by.when?.id, "c");
    assert.equal(by.agenda, undefined);
    assert.deepEqual(Object.keys(by).sort(), ["venue", "when"]);
  });
});
