import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { transcriptRowLabel } from "./transcript.ts";

describe("transcript row accessible name", () => {
  it("separates timestamp, speaker and sentence with speakable punctuation", () => {
    assert.equal(
      transcriptRowLabel({ speaker: "화자 1", start_sec: 0, text: "Synthetic line 0" }),
      "00:00:00 화자 1: Synthetic line 0",
    );
  });

  it("normalizes server speaker labels and formats the timestamp", () => {
    assert.equal(
      transcriptRowLabel({ speaker: "spk_1", start_sec: 65, text: "둘째 줄" }),
      "00:01:05 화자 1: 둘째 줄",
    );
  });

  it("omits the speaker separator when no speaker is stored", () => {
    assert.equal(transcriptRowLabel({ speaker: "", start_sec: 3.2, text: "말" }), "00:00:03 말");
  });
});
