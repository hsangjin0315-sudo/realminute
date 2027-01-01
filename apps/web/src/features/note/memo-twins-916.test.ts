import assert from "node:assert/strict";
import { describe, it } from "node:test";
import type { MemoBlock } from "../../types.ts";
import { blockLabel, memoAriaLabel } from "./memo-ops.ts";
import { createBench } from "./memo-sync-fake.ts";
import { screenLines } from "./memo-sync.ts";

const stamped = (id: string, text: string): MemoBlock => ({
  id,
  text,
  clockTs: "2026-11-12T00:00:06.000Z",
  audioSec: 6,
  source: "recording",
  updatedTs: "2026-11-12T00:00:06.000Z",
});

describe("twin first memos stay distinguishable and expandable", () => {
  it("two screens seed distinct empty blocks", () => {
    const b = createBench([]);
    const a = b.open("A");
    const o = b.open("B");
    assert.notEqual(a.sync.order[0], o.sync.order[0]);
  });

  it("simultaneous first memos both survive on both screens", () => {
    const b = createBench([]);
    const a = b.open("A");
    const o = b.open("B");
    b.step(a, { t: "input", id: a.sync.order[0], text: "가영의 첫 메모" });
    b.step(o, { t: "input", id: o.sync.order[0], text: "나영의 첫 메모" });
    b.settle();
    for (const s of [a, o]) {
      const texts = screenLines(s.sync).filter((l) => l.text.trim()).map((l) => l.text);
      assert.ok(texts.includes("가영의 첫 메모"));
      assert.ok(texts.includes("나영의 첫 메모"));
    }
    const stored = b.server.blocks().map((l) => l.text);
    assert.ok(stored.includes("가영의 첫 메모"));
    assert.ok(stored.includes("나영의 첫 메모"));
  });

  it("same-timestamp memos share a visual label but not an accessible name", () => {
    const first = stamped("m1", "가영의 첫 메모");
    const second = stamped("m2", "나영의 첫 메모");
    assert.equal(blockLabel(first), blockLabel(second));
    assert.notEqual(memoAriaLabel(first, 0), memoAriaLabel(second, 1));
  });

  it("an empty block keeps its composer name", () => {
    assert.equal(memoAriaLabel({ ...stamped("m0", ""), text: "" }, 2), "새 메모 블록");
  });

  it("a new line can always be added after the last filled line", () => {
    const b = createBench([]);
    const a = b.open("A");
    const o = b.open("B");
    b.step(a, { t: "input", id: a.sync.order[0], text: "가영의 첫 메모" });
    b.step(o, { t: "input", id: o.sync.order[0], text: "나영의 첫 메모" });
    b.settle();
    const last = a.sync.order.at(-1)!;
    const focus = b.step(a, { t: "enter", after: last }).focus!;
    assert.equal(a.sync.lines.get(focus)?.text ?? null, "");
    b.step(a, { t: "input", id: focus, text: "세 번째 메모" });
    b.settle();
    assert.ok(b.server.blocks().some((l) => l.text === "세 번째 메모"));
  });
});
