import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { activeSegmentIndex, findTimestamps, loadSegmentPages, searchSegments, speakerLabel } from "./transcript.ts";
import { audioErrorText, clampSeek, fmtSpoken, isSeekableDuration, sliderValueText } from "./player-core.ts";

describe("speakerLabel", () => {
  it("never shows raw spk ids", () => {
    assert.equal(speakerLabel("spk_1"), "화자 1");
    assert.equal(speakerLabel("spk_12"), "화자 12");
    assert.equal(speakerLabel("spk:0"), "화자 1");
    assert.equal(speakerLabel("화자2"), "화자 2");
    assert.equal(speakerLabel("화자 3"), "화자 3");
    assert.equal(speakerLabel("  "), "");
    assert.equal(speakerLabel(undefined), "");
  });
  it("keeps a name a person gave", () => {
    assert.equal(speakerLabel("박서연 팀장"), "박서연 팀장");
  });
});

describe("activeSegmentIndex", () => {
  const segs = [0, 10, 20, 35].map((start_sec) => ({ start_sec }));
  it("finds the last line that has started", () => {
    assert.equal(activeSegmentIndex(segs, -1), 0 - 1);
    assert.equal(activeSegmentIndex(segs, 0), 0);
    assert.equal(activeSegmentIndex(segs, 9.9), 0);
    assert.equal(activeSegmentIndex(segs, 10), 1);
    assert.equal(activeSegmentIndex(segs, 34), 2);
    assert.equal(activeSegmentIndex(segs, 9999), 3);
  });
  it("handles empty lists and a first line after zero", () => {
    assert.equal(activeSegmentIndex([], 5), -1);
    assert.equal(activeSegmentIndex([{ start_sec: 4 }], 3), -1);
    assert.equal(activeSegmentIndex(segs, Number.NaN), -1);
  });
  it("stays fast on a long meeting", () => {
    const many = Array.from({ length: 50000 }, (_, i) => ({ start_sec: i }));
    assert.equal(activeSegmentIndex(many, 31234.5), 31234);
  });
});

describe("searchSegments", () => {
  const segs = [
    { speaker: "spk_1", text: "Budget draft is due Friday" },
    { speaker: "spk_2", text: "예산 초안은 금요일까지" },
    { speaker: "spk_1", text: "Nothing else" },
  ];
  it("matches text case-insensitively and by shown speaker name", () => {
    assert.deepEqual(searchSegments(segs, "budget"), [0]);
    assert.deepEqual(searchSegments(segs, "예산"), [1]);
    assert.deepEqual(searchSegments(segs, "화자 1"), [0, 2]);
  });
  it("returns nothing for a blank query", () => {
    assert.deepEqual(searchSegments(segs, "  "), []);
  });
});

describe("loadSegmentPages", () => {
  it("follows pages to the end and sorts by start", async () => {
    const pages: Record<number, { segments: unknown[]; next_offset: number | null }> = {
      0: { segments: [{ start_sec: 5, text: "b" }], next_offset: 1 },
      1: { segments: [{ start_sec: 1, text: "a" }, { text: "no start" }], next_offset: null },
    };
    const out = await loadSegmentPages(async (o) => pages[o], () => true);
    assert.deepEqual(out?.map((s) => s.text), ["a", "b"]);
  });
  it("returns null when the meeting changed", async () => {
    let alive = true;
    const out = await loadSegmentPages(async () => { alive = false; return { segments: [], next_offset: null }; }, () => alive);
    assert.equal(out, null);
  });
  it("rejects a continuation that does not advance", async () => {
    await assert.rejects(loadSegmentPages(async () => ({ segments: [], next_offset: 0 }), () => true), /continuation/);
  });
});

describe("findTimestamps", () => {
  it("finds bracketed and bare timestamps with their seconds", () => {
    const hits = findTimestamps("결정 [12:34] 그리고 00:01:05 이후, [1:02:03] 도 있다");
    assert.deepEqual(hits.map((h) => [h.text, h.sec]), [["[12:34]", 754], ["00:01:05", 65], ["[1:02:03]", 3723]]);
  });
  it("does not treat a bare clock time as a timestamp", () => {
    assert.deepEqual(findTimestamps("회의는 13:30에 시작, 일시: 2026-09-28 13:30~"), []);
  });
  it("skips impossible minutes or seconds and longer digit chains", () => {
    assert.deepEqual(findTimestamps("[99:99] 12:61:00 1:2:3:4 100:20:30"), []);
  });
});

describe("player-core", () => {
  it("speaks durations", () => {
    assert.equal(fmtSpoken(754), "12분 34초");
    assert.equal(fmtSpoken(47 * 60), "47분");
    assert.equal(fmtSpoken(34), "34초");
    assert.equal(fmtSpoken(3725), "1시간 2분");
    assert.equal(fmtSpoken(Number.NaN), "0초");
  });
  it("builds the slider text", () => {
    assert.equal(sliderValueText(754, 47 * 60), "12분 34초 / 47분");
    assert.equal(sliderValueText(754, Number.POSITIVE_INFINITY), "12분 34초");
    assert.equal(sliderValueText(5, null), "5초");
  });
  it("clamps seeks", () => {
    assert.equal(clampSeek(-5, 100), 0);
    assert.equal(clampSeek(500, 100), 100);
    assert.equal(clampSeek(500, Number.POSITIVE_INFINITY), 500);
  });
  it("tells a finite duration from a cue-less recording", () => {
    assert.equal(isSeekableDuration(120), true);
    assert.equal(isSeekableDuration(Number.POSITIVE_INFINITY), false);
    assert.equal(isSeekableDuration(Number.NaN), false);
  });
  it("explains audio failures in plain words", () => {
    assert.equal(audioErrorText(404).kind, "missing");
    assert.match(audioErrorText(500).text, /오류 500/);
    assert.match(audioErrorText(null).text, /연결/);
    assert.match(audioErrorText(206).text, /형식/);
  });
});
