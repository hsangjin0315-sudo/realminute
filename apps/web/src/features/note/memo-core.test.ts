import assert from "node:assert/strict";
import { test } from "node:test";
import type { MemoBlock } from "../../types.ts";
import { fromWire, memoMatchesSaved, startMsOf, stampAt, toWire } from "./memo-core.ts";

const block = (id: string, text: string, extra: Partial<MemoBlock> = {}): MemoBlock => ({
  id, text, clockTs: null, audioSec: null, source: "post", updatedTs: null, ...extra,
});

test("wire form drops empty lines and trailing spaces", () => {
  const wire = toWire([block("b1", "안건  \n둘째 "), block("b2", "  ")]);
  assert.deepEqual(wire, [{ id: "b1", text: "안건\n둘째", clock_ts: null, audio_sec: null, source: "post", updated_ts: null }]);
  assert.deepEqual(fromWire(wire)[0].text, "안건\n둘째");
  assert.deepEqual(fromWire([{ text: "id 없음" }, null, "x"]), []);
});
test("memo time follows the recording start", () => {
  const stamped = (startedAt: string | null, atMs: number) =>
    stampAt(block("s", "x"), atMs, { source: "recording", startMs: startMsOf(startedAt) });
  const at = Date.parse("2026-10-13T10:01:30+09:00");
  assert.equal(stamped("2026-10-13T10:00:00+09:00", at).audioSec, 90);
  assert.equal(stamped(null, at).audioSec, null);
  assert.equal(stamped("아님", at).audioSec, null);
  assert.equal(stamped("2026-10-13T10:05:00+09:00", at).audioSec, 0);
});
test("a stamp is set once and only a recording clock measures seconds", () => {
  const pre = stampAt(block("p", "x"), 5000, { source: "pre", startMs: 1000 });
  assert.deepEqual([pre.source, pre.audioSec, pre.clockTs, pre.updatedTs], ["pre", null, new Date(5000).toISOString(), new Date(5000).toISOString()]);
  const again = stampAt(pre, 9000, { source: "recording", startMs: 1000 });
  assert.equal(again.clockTs, new Date(5000).toISOString());
  assert.equal(again.source, "pre");
});
test("memoMatchesSaved compares the stored form, not the editing form", () => {
  const saved = [block("b1", "안건")];
  // 빈 꼬리줄·줄 끝 공백은 저장될 때 빠지므로 되쓸 게 없다.
  assert.equal(memoMatchesSaved([block("b1", "안건"), block("e", "  ")], saved), true);
  assert.equal(memoMatchesSaved([block("b1", "안건  ")], saved), true);
  // 다른 줄·다른 글자는 되쓴다.
  assert.equal(memoMatchesSaved([block("b2", "안건")], saved), false);
});