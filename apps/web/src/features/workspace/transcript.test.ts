import { it } from "node:test";
import assert from "node:assert/strict";
import { cleanSegments, seekSecond } from "./transcript.ts";

it("keeps only playable segments with speaker, times, and text", () => {
  const segs = cleanSegments([
    { speaker: "spk_1", start_sec: 1.5, end_sec: 4.0, text: "first line" },
    { speaker: "spk_1", start_sec: "junk", end_sec: 3.0, text: "bad time" },
    { speaker: "spk_1", start_sec: 1.0, end_sec: 2.0, text: "   " },
    "not a dict",
  ]);
  assert.equal(segs.length, 1);
  assert.deepEqual(segs[0], { speaker: "spk_1", start_sec: 1.5, end_sec: 4.0, text: "first line" });
  assert.deepEqual(cleanSegments(null), []);
});

it("seeks to the segment start and never before zero", () => {
  assert.equal(seekSecond({ start_sec: 12.5 }), 12.5);
  assert.equal(seekSecond({ start_sec: -3 }), 0);
  assert.equal(seekSecond({ start_sec: Number.NaN }), 0);
});
