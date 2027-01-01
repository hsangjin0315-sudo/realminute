import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { describe, it } from "node:test";
import { APPLY_CASES, SID, val } from "./memo-sync-fake.ts";
import type { LineResult } from "./memo-sync.ts";

const { memoStore, tokenOf } = createRequire(import.meta.url)("../../../tests/memo-wire.cjs");
const META0 = val("");
const seed = () => [["L1", "one"], ["L2", "two"]].map(([id, text]) => ({ id, ...META0, text }));

describe("browser-test memo wire mirrors the fake apply table", () => {
  it("computes the same token as the fake", () => {
    assert.equal(memoStore(seed()).read().memo_lines[0].token, tokenOf(val("one")));
  });
  for (const c of APPLY_CASES) {
    it(c.row, () => {
      const store = memoStore(c.lines ? c.lines.map(([id, text]) => ({ id, ...META0, text })) : seed());
      for (const op of c.before ?? []) assert.equal(store.post({ session_id: SID, memo_lines: [op] }).status, 200);
      const out = store.post({ session_id: SID, memo_lines: c.ops });
      assert.equal(out.status, 200);
      const results = (out.data as { results: LineResult[] }).results;
      assert.deepEqual(results.map((r) => r.status), c.statuses);
      if (c.order) assert.deepEqual(store.state.order, c.order);
      for (const [id, text] of Object.entries(c.texts ?? {})) assert.equal(store.state.lines.get(id)?.text ?? null, text, id);
    });
  }
});
