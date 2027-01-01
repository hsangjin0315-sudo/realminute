import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { APPLY_CASES, Ledger, SID, createMemoServer, tokenOf, val } from "./memo-sync-fake.ts";
import type { LineResult, MemoOp } from "./memo-sync.ts";

const INIT: [string, string][] = [["L1", "one"], ["L2", "two"]];
const post = (srv: ReturnType<typeof createMemoServer>, ops: MemoOp[]) => srv.post({ session_id: SID, memo_lines: ops }, "rev0");

describe("memo ledger ownership", () => {
  it("counts an editor's retained copy of initial saved text", () => {
    const ledger = new Ledger();
    ledger.addSaved(["[I001]"]);
    ledger.retain("A", "saved [I001]");
    const result = ledger.judge("");
    assert.deepEqual(result.lost, []);
    assert.deepEqual(result.retainedOnly, ["[I001]"]);
  });

  it("still reports initial text lost when nobody retains it", () => {
    const ledger = new Ledger();
    ledger.addSaved(["[I002]"]);
    assert.deepEqual(ledger.judge("").lost, ["[I002]"]);
  });

  it("requires the actual writer to retain newly typed text", () => {
    const ledger = new Ledger();
    ledger.addTyped("B", ["[B001]"]);
    ledger.retain("A", "foreign [B001]");
    assert.deepEqual(ledger.judge("").lost, ["[B001]"]);
    ledger.retain("B", "own [B001]");
    assert.deepEqual(ledger.judge("").lost, []);
    assert.deepEqual(ledger.judge("").retainedOnly, ["[B001]"]);
  });
});

describe("fake memo server apply table", () => {
  for (const c of APPLY_CASES) {
    it(c.row, () => {
      const srv = createMemoServer(c.lines ?? INIT);
      for (const op of c.before ?? []) assert.equal(post(srv, [op]).status, 200);
      const out = post(srv, c.ops);
      assert.equal(out.status, 200);
      const results = (out.data as { results: LineResult[] }).results;
      assert.deepEqual(results.map((r) => r.id), c.ops.map((o) => o.id), "results in op order, keyed by id");
      assert.deepEqual(results.map((r) => r.status), c.statuses);
      if (c.groupFailed !== undefined) assert.deepEqual(results.filter((_, i) => c.ops[i].group).map((r) => !!r.group_failed), c.ops.filter((o) => o.group).map(() => c.groupFailed));
      for (const r of results) if (r.status === "conflict") assert.ok(r.value && r.token && typeof r.rev === "number", "a conflict carries the current value, token and rev");
      if (c.order) assert.deepEqual(srv.srv.order, c.order);
      for (const [id, text] of Object.entries(c.texts ?? {})) assert.equal(srv.srv.lines.get(id)?.text ?? null, text, id);
    });
  }

  it("refuses a body with another key, a repeated line or a bad write id", () => {
    const srv = createMemoServer(INIT);
    const ok = { op: "put", id: "L1", base: tokenOf(val("one")), value: val("uno"), write: "w1" };
    assert.equal(srv.post({ session_id: SID, memo_lines: [ok], memo_blocks: [] }, "rev0").status, 400);
    assert.equal(srv.post({ session_id: SID, memo_lines: [ok, { ...ok, write: "w2" }] }, "rev0").status, 400);
    assert.equal(srv.post({ session_id: SID, memo_lines: [{ ...ok, write: "w:1" }] }, "rev0").status, 400);
    assert.equal(srv.srv.lines.get("L1")!.text, "one");
  });

  it("answers 412 to another revision and 404 to a trashed meeting", () => {
    const srv = createMemoServer(INIT);
    assert.equal(srv.post({ session_id: SID, memo_lines: [] }, "old").status, 412);
    srv.srv.gone = true;
    assert.equal(srv.read("rev0").status, 404);
  });

  it("keeps only the last write id per line across a restart", () => {
    const srv = createMemoServer(INIT);
    post(srv, [{ op: "put", id: "L1", base: tokenOf(val("one")), value: val("uno"), write: "w1" }]);
    post(srv, [{ op: "put", id: "L1", base: tokenOf(val("uno")), value: val("dos"), write: "w2" }]);
    srv.restartKeepingLastWrites();
    const again = (write: string, text: string) => (post(srv, [{ op: "put", id: "L1", base: tokenOf(val("one")), value: val(text), write }]).data as { results: LineResult[] }).results[0].status;
    assert.equal(again("w2", "dos"), "ok");
    assert.equal(again("w1", "uno"), "conflict");
  });

  it("broadcasts each change with the line before it and a rising rev", () => {
    const srv = createMemoServer(INIT);
    const seen: { id: string; after: string | null | undefined; rev: number; line: unknown }[] = [];
    srv.srv.onLine = (m) => seen.push({ id: m.id, after: m.after, rev: m.rev, line: m.line });
    post(srv, [{ op: "put", id: "N", base: null, value: val("new"), after: "L1", write: "w1" }, { op: "del", id: "L2", base: tokenOf(val("two")), write: "w2" }]);
    assert.deepEqual(seen.map(({ id, after, rev }) => ({ id, after, rev })), [{ id: "N", after: "L1", rev: 1 }, { id: "L2", after: null, rev: 2 }]);
    assert.equal(seen[1].line, null);
  });
});
