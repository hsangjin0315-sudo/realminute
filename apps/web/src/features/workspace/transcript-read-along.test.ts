import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { alignWords, cleanSegments, wordProgress } from "./transcript.ts";

const timed = (word: string, start_sec: number, end_sec: number) => ({ word, start_sec, end_sec });

describe("word timing validation", () => {
  it("keeps words that follow the displayed text in order", () => {
    const segs = cleanSegments([{
      speaker: "spk_1", start_sec: 0, end_sec: 6, text: "발표 자료 초안을 공유하겠습니다.",
      words: [timed("발표", 0, 1), timed("자료", 1, 2), timed("초안을", 2, 3), timed("공유하겠습니다.", 3, 6)],
    }]);
    assert.equal(segs[0]?.words?.length, 4);
    assert.deepEqual(segs[0]?.words?.[3], { word: "공유하겠습니다.", start_sec: 3, end_sec: 6 });
  });

  it("drops the whole list when a word cannot follow the text", () => {
    const segs = cleanSegments([{
      speaker: "spk_1", start_sec: 0, end_sec: 4, text: "공유하겠습니다.",
      words: [timed("공유하겠습니다.", 0, 1), timed("없는낱말", 1, 2)],
    }]);
    assert.equal(segs[0]?.words, undefined);
    assert.equal(segs[0]?.text, "공유하겠습니다.");
  });

  it("skips broken entries and clamps bounds into the segment", () => {
    const segs = cleanSegments([{
      speaker: "spk_1", start_sec: 2, end_sec: 8, text: "공유 정하기",
      words: [
        timed("공유", -5, 3),
        { word: "   ", start_sec: 3, end_sec: 4 },
        { word: "정하기", start_sec: Number.NaN, end_sec: 5 },
        timed("정하기", 5, 50),
        "junk",
      ],
    }]);
    assert.deepEqual(segs[0]?.words, [
      { word: "공유", start_sec: 2, end_sec: 3 },
      { word: "정하기", start_sec: 5, end_sec: 8 },
    ]);
  });

  it("leaves legacy segments without usable words untouched", () => {
    const [plain, empty, huge] = cleanSegments([
      { speaker: "spk_1", start_sec: 0, end_sec: 2, text: "공유하겠습니다." },
      { speaker: "spk_1", start_sec: 0, end_sec: 2, text: "공유하겠습니다.", words: [] },
      { speaker: "spk_1", start_sec: 0, end_sec: 2, text: "공유", words: Array.from({ length: 513 }, (_, i) => timed("공유", i, i + 1)) },
    ]);
    assert.equal(plain?.words, undefined);
    assert.equal(empty?.words, undefined);
    assert.equal(huge?.words, undefined);
  });
});

describe("word alignment", () => {
  it("walks repeated words forward through the text", () => {
    const aligned = alignWords("공유 공유", [timed("공유", 0, 1), timed("공유", 1, 2)]);
    assert.deepEqual(aligned?.map((w) => [w.start, w.end]), [[0, 2], [3, 5]]);
  });

  it("steps over spaces and punctuation between words", () => {
    const aligned = alignWords("안녕하세요, 반갑습니다.", [timed("안녕하세요", 0, 1), timed("반갑습니다", 1, 2)]);
    assert.deepEqual(aligned?.map((w) => [w.start, w.end]), [[0, 5], [7, 12]]);
  });

  it("rejects swapped words and text cut off mid-word", () => {
    assert.equal(alignWords("공유 일정", [timed("일정", 0, 1), timed("공유", 1, 2)]), null);
    assert.equal(alignWords("공유하겠", [timed("공유하겠습니다.", 0, 1)]), null);
  });
});

describe("word progress", () => {
  const line = alignWords("공유 일정", [timed("공유", 0, 2), timed("일정", 4, 6)]) ?? [];
  const end = line[line.length - 1]?.end ?? 0;

  it("stays at the start before the first word and at the end after the last", () => {
    assert.equal(wordProgress(line, -1), 0);
    assert.equal(wordProgress(line, 1), 1);
    assert.equal(wordProgress(line, 3), 2);
    assert.equal(wordProgress(line, 6), end);
    assert.equal(wordProgress(line, 99), end);
    assert.equal(wordProgress(line, Number.NaN), 0);
  });

  it("counts glyphs instead of code units inside a word", () => {
    const emoji = alignWords("A😀", [timed("A😀", 0, 2)]) ?? [];
    assert.equal(wordProgress(emoji, 0.7), 0);
    assert.equal(wordProgress(emoji, 1), 1);
    assert.equal(wordProgress(emoji, 2), 3);
  });
});
