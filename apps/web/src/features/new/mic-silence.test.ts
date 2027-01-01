import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { createMicWatch, MIC_SILENT_MS, MIC_ZERO_MS, micProblemText, peakOf } from "./mic-silence.ts";

describe("mic watch", () => {
  it("names exact zero within seconds and a long quiet later", () => {
    const w = createMicWatch();
    assert.equal(w.feed(0, 0), null);
    assert.equal(w.feed(0, MIC_ZERO_MS), "zero");
    const q = createMicWatch();
    assert.equal(q.feed(5e-5, 0), null);
    assert.equal(q.feed(5e-5, MIC_ZERO_MS), null);
    assert.equal(q.feed(5e-5, MIC_SILENT_MS), "quiet");
    // 소리가 들어오면 바로 풀리고 처음부터 다시 센다.
    assert.equal(q.feed(0.01, MIC_SILENT_MS + 500), null);
    assert.equal(q.feed(5e-5, MIC_SILENT_MS + 1000), null);
  });

  it("muted or ended tracks are reported at once", () => {
    assert.equal(createMicWatch().feed(0.5, 0, { muted: true }), "muted");
    assert.equal(createMicWatch().feed(0.5, 0, { ended: true, muted: true }), "ended");
  });

  it("quiet room noise is not silence", () => {
    const w = createMicWatch();
    assert.equal(w.feed(0.001, 0), null);
    assert.equal(w.feed(0.001, MIC_SILENT_MS * 2), null);
    assert.equal(peakOf(new Float32Array([0, -0.25, 0.1])), 0.25);
  });

  it("text names the device and other microphones", () => {
    const t = micProblemText("zero", "Microphone (Realtek)", 2);
    assert.match(t, /「Microphone \(Realtek\)」에서 소리가 0/);
    assert.match(t, /다른 마이크가 2개/);
    assert.equal(micProblemText(null, "x", 1), "");
    assert.doesNotMatch(micProblemText("ended", "", 0), /다른 마이크/);
  });
});
