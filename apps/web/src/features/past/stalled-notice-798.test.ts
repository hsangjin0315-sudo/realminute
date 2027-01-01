import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";

const src = readFileSync(join(import.meta.dirname, "MeetingNotices.tsx"), "utf8");

function stalledBlock(): string {
  const start = src.indexOf("function StalledNotice");
  assert.ok(start >= 0, "StalledNotice must exist");
  const end = src.indexOf("\nfunction ", start + 1);
  return src.slice(start, end < 0 ? undefined : end);
}

describe("stalled notice live region (issue 798)", () => {
  it("announces the stall once without the ticking timer inside the live region", () => {
    const block = stalledBlock();
    const liveAt = block.indexOf('role="status"');
    assert.ok(liveAt >= 0, "stall transition must keep one polite status announcement");
    const liveOpen = block.lastIndexOf("<p", liveAt);
    const liveClose = block.indexOf("</p>", liveAt);
    assert.ok(liveOpen >= 0 && liveClose > liveAt, "live announcement must be a paragraph");
    const liveText = block.slice(liveOpen, liveClose);
    assert.ok(!liveText.includes("audio_silence_sec"), "ticking silence value must not be inside role=status");
    assert.ok(!liveText.includes("fmtKoDuration"), "ticking duration must not be inside role=status");
  });

  it("keeps the ticking silence count and the stop button outside any live region", () => {
    const block = stalledBlock();
    assert.ok(block.includes("audio_silence_sec"), "visible silence count must remain");
    assert.ok(block.includes("녹음 마치기"), "stop action must remain");
    assert.ok(!block.includes("<Callout"), "StalledNotice must not use Callout (role=status) for timer/button");
    const liveMatches = [...block.matchAll(/role="status"/g)];
    assert.equal(liveMatches.length, 1, "exactly one static live announcement");
    const liveClose = block.indexOf("</p>", block.indexOf('role="status"'));
    assert.ok(block.indexOf("audio_silence_sec", liveClose) >= 0, "timer text must come after (outside) the live paragraph");
    assert.ok(block.indexOf("녹음 마치기", liveClose) >= 0, "stop button must come after (outside) the live paragraph");
    const outerCard = block.indexOf("<StopRecordingNotice", block.indexOf("return"));
    const outerProps = block.slice(outerCard, block.indexOf("/>", outerCard));
    assert.ok(outerCard >= 0 && !/\brole=/.test(outerProps), "outer notice box must not be a live region");
  });
});
