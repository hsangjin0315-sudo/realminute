import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { META0, SID, createBench, createMemoServer, tokenOf, val, type Bench, type BenchScreen } from "./memo-sync-fake.ts";
import {
  BODY_MAX_BYTES, COPY_WATCH_MS, UNPASTED_CUT_MS, carryMemo, chunkOps, lineBusy, memoSettled, openMemoSync, screenLines, stepMemo, unsavedMemo,
  type MemoInput, type MemoOp, type SnapLine, type WriteAnswer,
} from "./memo-sync.ts";
import type { Splice } from "./text-merge.ts";

const input = (b: Bench, s: BenchScreen, id: string, text: string, splice?: Splice) => b.step(s, { t: "input", id, text, splice });
const enter = (b: Bench, s: BenchScreen, after: string) => b.step(s, { t: "enter", after }).focus!;
const remove = (b: Bench, s: BenchScreen, id: string) => b.step(s, { t: "remove", id });
const clip = (b: Bench, s: BenchScreen, kind: "cut" | "copy", id: string, text: string) => b.step(s, { t: "clip", kind, id, text });
const paste = (b: Bench, s: BenchScreen, id: string, text: string) => b.step(s, { t: "paste", id, text });
const opsOf = (s: BenchScreen): MemoOp[] => s.outbox.flatMap((p) => p.body.memo_lines);
const kinds = (s: BenchScreen) => s.notices.map((n) => n.kind);
const utf8 = (v: unknown) => Buffer.byteLength(JSON.stringify(v));
function converged(b: Bench) {
  for (const s of b.screens) if (!s.sync.closed) assert.deepEqual(b.texts(s), b.serverTexts(), `${s.id} matches the server`);
}

describe("memo sync rules (spec §7.1)", () => {
  it("1. saves changed lines together 300 ms after the last edit, one write per line in flight", () => {
    const b = createBench([["L0", "zero"], ["L1", "one"]]);
    const a = b.open("A");
    input(b, a, "L0", "zero!");
    b.wait(200);
    input(b, a, "L1", "one!");
    assert.equal(a.timer, b.now + 300);
    b.flush(a);
    assert.deepEqual(opsOf(a).map((o) => o.id), ["L0", "L1"]);
    const flight = b.arrive(a);
    input(b, a, "L0", "zero!!");
    b.flush(a);
    assert.equal(a.outbox.length, 0, "the second edit waits for the first write's answer");
    b.answer(flight);
    b.flush(a);
    assert.deepEqual(opsOf(a).map((o) => [o.id, (o as { value: { text: string } }).value.text]), [["L0", "zero!!"]]);
  });

  it("1. does not send or apply the server value while composing", () => {
    const b = createBench([["L0", "가나"]]);
    const a = b.open("A"), o = b.open("B");
    b.step(a, { t: "compose", id: "L0", on: true });
    input(b, a, "L0", "가나ㄷ");
    input(b, o, "L0", "앞 가나");
    b.flush(o);
    b.answer(b.arrive(o));
    b.deliver(a);
    b.flush(a);
    assert.equal(a.outbox.length, 0);
    assert.equal(b.text(a, "L0"), "가나ㄷ", "the composition is untouched");
    input(b, a, "L0", "가나다");
    b.step(a, { t: "compose", id: "L0", on: false });
    assert.equal(b.text(a, "L0"), "앞 가나다");
    b.settle();
    converged(b);
  });

  it("2. merges a conflict three-way and resends; an overlap keeps my text aside and shows the server", () => {
    const b = createBench([["L0", "alpha beta"]]);
    const a = b.open("A"), o = b.open("B");
    input(b, o, "L0", "alpha beta gamma");
    b.flush(o);
    b.answer(b.arrive(o));
    input(b, a, "L0", "ALPHA beta");
    b.settle();
    assert.deepEqual(b.serverTexts(), [["L0", "ALPHA beta gamma"]]);
    input(b, o, "L0", "x");
    b.flush(o);
    b.answer(b.arrive(o));
    input(b, a, "L0", "ALPHA beta gamma!");
    b.settle();
    assert.deepEqual(a.notices.map((n) => [n.kind, n.text]), [["overlap", "ALPHA beta gamma!"]]);
    converged(b);
  });

  it("3. a snapshot keeps lines newer than it and applies later broadcasts", () => {
    const b = createBench([["L0", "zero"], ["L1", "one"]]);
    const a = b.open("A"), o = b.open("B");
    const old = b.server.read("rev0").data as never;
    input(b, o, "L1", "one!");
    b.flush(o);
    b.answer(b.arrive(o));
    b.deliver(a);
    b.step(a, { t: "loaded", snap: old });
    assert.equal(b.text(a, "L1"), "one!");
  });

  it("3. a line missing from the snapshot while it is sending is dropped after the answer", () => {
    const b = createBench([["L0", "zero"], ["L1", "one"]]);
    const a = b.open("A"), o = b.open("B");
    input(b, a, "L1", "one!");
    b.flush(a);
    input(b, o, "L1", "");
    remove(b, o, "L1");
    b.flush(o);
    b.answer(b.arrive(o));
    b.load(a);
    assert.ok(a.sync.lines.has("L1"), "kept while its write is in flight");
    b.answer(b.arrive(a));
    assert.equal(a.sync.lines.has("L1"), false);
    assert.deepEqual(kinds(a), ["deleted-kept"], "my sent text stays as a new line");
  });

  it("4. an older or repeated broadcast does not move a line", () => {
    const b = createBench([["L0", "zero"], ["L1", "one"]]);
    const a = b.open("A");
    b.step(a, { t: "remote", msg: { id: "L1", line: val("one"), token: tokenOf(val("one")), after: null, rev: 0 } });
    assert.deepEqual(a.sync.order, ["L0", "L1"]);
  });

  it("new lines in one flush keep server and screen order without chaining on unconfirmed rows", () => {
    const b = createBench([["L0", "zero"]]);
    const a = b.open("A");
    const n1 = enter(b, a, "L0");
    input(b, a, n1, "second");
    const n2 = enter(b, a, n1);
    input(b, a, n2, "third");
    const before = [...a.sync.order];
    b.flush(a);
    const puts = opsOf(a).filter((o) => o.op === "put");
    for (const p of puts) {
      const after = (p as { after?: string | null }).after ?? null;
      assert.ok(after === null || after === "L0", `new create ${p.id} anchors only to confirmed predecessor, got ${after}`);
    }
    const flight = b.arrive(a);
    b.answer(flight);
    b.deliver(a);
    assert.deepEqual(b.serverTexts().map(([id]) => id), before);
    assert.deepEqual(a.sync.order, before);
    for (const s of b.screens) for (const m of s.inbox.splice(0)) b.step(s, { t: "remote", msg: m });
    assert.deepEqual(a.sync.order, before);
  });

  it("a late snapshot cannot undo a newer deletion snapshot", () => {
    const b = createBench([["L0", "zero"], ["L1", "tail"]]);
    const a = b.open("A");
    const stale = b.server.read(b.server.srv.revision).data as { memo_rev: number; memo_lines: SnapLine[] };
    const base = stale.memo_lines.find((l) => l.id === "L0")!.token;
    b.server.post({ session_id: SID, memo_lines: [{ op: "del", id: "L0", base, write: "peer-delete" }] }, b.server.srv.revision);
    b.load(a);
    const expected = b.texts(a);
    const rev = a.sync.rev;
    b.step(a, { t: "loaded", snap: stale });
    assert.deepEqual(b.texts(a), expected);
    assert.equal(a.sync.rev, rev);
  });

  it("a gone response keeps a late snapshot from reviving the old line", () => {
    const b = createBench([["L0", "zero"], ["L1", "tail"]]);
    const a = b.open("A");
    const stale = b.server.read(b.server.srv.revision).data as { memo_rev: number; memo_lines: SnapLine[] };
    input(b, a, "L0", "zero!");
    b.flush(a);
    const base = stale.memo_lines.find((l) => l.id === "L0")!.token;
    b.server.post({ session_id: SID, memo_lines: [{ op: "del", id: "L0", base, write: "peer-delete" }] }, b.server.srv.revision);
    b.answer(b.arrive(a));
    const expected = b.texts(a);
    assert.ok(expected.some(([, text]) => text === "zero!"));
    b.step(a, { t: "loaded", snap: stale });
    assert.deepEqual(b.texts(a), expected);
    assert.equal(a.sync.lines.has("L0"), false);
  });

  it("a confirmed composing predecessor keeps a new line in place", () => {
    const b = createBench([["L0", "zero"], ["L1", "one"], ["L2", "tail"]]);
    const a = b.open("A");
    const id = enter(b, a, "L1");
    input(b, a, id, "new line");
    const expected = [...a.sync.order];
    b.step(a, { t: "compose", id: "L1", on: true });
    b.flush(a);
    b.answer(b.arrive(a));
    b.deliver(a);
    assert.deepEqual(b.serverTexts().map(([lid]) => lid), expected);
    assert.deepEqual(a.sync.order, expected);
  });

  it("a snapshot that drops a composing line waits for the composition to end", () => {
    const b = createBench([["L0", "기준"], ["L1", "다른 줄"]]);
    const a = b.open("A"), o = b.open("B");
    b.step(a, { t: "compose", id: "L0", on: true });
    input(b, a, "L0", "기준ㄷ");
    input(b, o, "L0", "");
    remove(b, o, "L0");
    b.flush(o);
    b.answer(b.arrive(o));
    b.load(a);
    assert.ok(a.sync.lines.has("L0"), "the composing source survives the read");
    input(b, a, "L0", "기준다");
    b.step(a, { t: "compose", id: "L0", on: false });
    assert.ok(screenLines(a.sync).some((l) => l.text === "기준다"), "the final composition stays in the original or a recovered line");
  });

  it("a dirty line after an unsent blank line still saves", () => {
    const b = createBench([["L0", "zero"]]);
    const a = b.open("A");
    const blank = enter(b, a, "L0");
    const typed = enter(b, a, blank);
    input(b, a, typed, "content");
    b.flush(a);
    assert.ok(opsOf(a).some((o) => o.id === typed), "typed line saves past a never-sent empty line");
  });

  it("5. a deleted line hides at once and is deleted only in the version I saw", () => {
    const b = createBench([["L0", "zero"], ["L1", ""]]);
    const a = b.open("A"), o = b.open("B");
    remove(b, a, "L1");
    assert.deepEqual(a.sync.order, ["L0"]);
    input(b, o, "L1", "typed [B001]");
    b.flush(o);
    b.answer(b.arrive(o));
    b.settle();
    assert.ok(kinds(a).includes("delete-refused"));
    assert.equal(b.text(a, "L1"), "typed [B001]");
    converged(b);
  });

  it("6. restoring a removed line uses a new id at its place", () => {
    const b = createBench([["L0", "zero"], ["L1", ""], ["L2", "two"]]);
    const a = b.open("A");
    remove(b, a, "L1");
    const back = b.step(a, { t: "restore" }).focus!;
    assert.notEqual(back, "L1");
    assert.deepEqual(a.sync.order, ["L0", back, "L2"]);
  });

  it("8. leaving sends unsaved lines with keepalive and keeps them on the device; reopening is silent when saved", () => {
    const b = createBench([["L0", "zero"]]);
    const a = b.open("A");
    input(b, a, "L0", "zero [A001]");
    b.step(a, { t: "leave" });
    assert.deepEqual([...a.kept], [["L0", "zero [A001]"]]);
    assert.ok(a.outbox.every((p) => p.keepalive));
    b.answer(b.arrive(a));
    const again = b.open("A", a.kept);
    assert.deepEqual(kinds(again), []);
    assert.equal(again.kept.size, 0);
  });

  it("leaving sends new lines in screen order", () => {
    const b = createBench([["L0", "zero"], ["Z", "tail"]]);
    const a = b.open("A");
    const first = enter(b, a, "L0");
    input(b, a, first, "first new line");
    const second = enter(b, a, "L0");
    input(b, a, second, "second new line");
    const expected = [...a.sync.order];
    b.step(a, { t: "leave" });
    for (const post of a.outbox) assert.equal(b.server.post(post.body, b.server.srv.revision).status, 200);
    const data = b.server.read(b.server.srv.revision).data as { memo_lines: SnapLine[] };
    assert.deepEqual(data.memo_lines.map((l) => l.id), expected);
  });

  it("8. a keepalive that never arrived turns into a kept-on-close notice when reopened", () => {
    const b = createBench([["L0", "zero"]]);
    const a = b.open("A");
    input(b, a, "L0", "zero [A001]");
    b.step(a, { t: "leave" });
    const again = b.open("A", a.kept);
    assert.deepEqual(again.notices.map((n) => [n.kind, n.text]), [["kept-on-close", "zero [A001]"]]);
  });
});

describe("memo moves (spec §7.2)", () => {
  it("1–2. a cut source waits for its paste, then both lines go as one group", () => {
    const b = createBench([["L0", "a [I001] b [I002]"]]);
    const a = b.open("A");
    clip(b, a, "cut", "L0", " b [I002]");
    input(b, a, "L0", "a [I001]");
    b.flush(a);
    assert.equal(a.outbox.length, 0);
    const n = enter(b, a, "L0");
    input(b, a, n, " b [I002]");
    paste(b, a, n, " b [I002]");
    b.flush(a);
    const ops = opsOf(a);
    assert.deepEqual(ops.map((o) => [o.op, o.id, o.base]), [["put", "L0", tokenOf(val("a [I001] b [I002]"))], ["put", n, null]]);
    assert.ok(ops[0].group && ops[0].group === ops[1].group);
  });

  it("2. a cut source removed before the paste goes as a del in the group", () => {
    const b = createBench([["L0", "zero"], ["L1", "move me"]]);
    const a = b.open("A");
    clip(b, a, "cut", "L1", "move me");
    input(b, a, "L1", "");
    remove(b, a, "L1");
    input(b, a, "L0", "zero move me");
    paste(b, a, "L0", "move me");
    b.flush(a);
    assert.deepEqual(opsOf(a).map((o) => [o.op, o.id, !!o.group]).sort(), [["del", "L1", true], ["put", "L0", true]]);
    b.settle();
    assert.deepEqual(b.serverTexts(), [["L0", "zero move me"]]);
  });

  it("3. copy, paste, clear: the cleared source joins the unconfirmed paste's group", () => {
    const b = createBench([["L0", "src"], ["L1", "dst"]]);
    const a = b.open("A");
    clip(b, a, "copy", "L0", "src");
    input(b, a, "L1", "dst src");
    paste(b, a, "L1", "src");
    input(b, a, "L0", "");
    b.flush(a);
    const ops = opsOf(a);
    assert.equal(ops.length, 2);
    assert.ok(ops[0].group && ops[0].group === ops[1].group);
  });

  it("a move between two new lines sends as one group", () => {
    const b = createBench([["L0", "zero"]]);
    const a = b.open("A");
    const src = enter(b, a, "L0");
    input(b, a, src, "left cargo");
    const dst = enter(b, a, src);
    clip(b, a, "cut", src, "cargo");
    input(b, a, src, "left ");
    paste(b, a, dst, "cargo");
    input(b, a, dst, "cargo");
    b.flush(a);
    const ops = opsOf(a);
    assert.ok(ops.some((o) => o.id === src) && ops.some((o) => o.id === dst), "new group members flush together");
    assert.ok(ops[0].group && ops[0].group === ops[1].group);
  });

  it("3. copy, paste confirmed, then clear: the clear is a plain edit", () => {
    const b = createBench([["L0", "src"], ["L1", "dst"]]);
    const a = b.open("A");
    clip(b, a, "copy", "L0", "src");
    input(b, a, "L1", "dst src");
    paste(b, a, "L1", "src");
    b.settle();
    input(b, a, "L0", "");
    b.flush(a);
    assert.deepEqual(opsOf(a).map((o) => [o.id, o.group ?? null]), [["L0", null]]);
  });

  it("a saved copy/paste schedules its watcher expiry instead of staying open", () => {
    const b = createBench([["L0", "copy me"], ["L1", "target"]]);
    const a = b.open("A");
    clip(b, a, "copy", "L0", "copy me");
    input(b, a, "L1", "target copy me");
    paste(b, a, "L1", "copy me");
    b.flush(a);
    b.answer(b.arrive(a));
    b.deliver(a);
    assert.ok(memoSettled(a.sync) || a.timer !== null, "a saved copy/paste settles or schedules its watcher expiry");
    b.wait(COPY_WATCH_MS);
    b.flush(a);
    assert.ok(memoSettled(a.sync), "the watcher expires without another input");
  });

  it("5. a refused group whose lines all merge is resent with the new tokens", () => {
    const b = createBench([["L0", "x one y two"], ["L1", "keep"]]);
    const a = b.open("A"), o = b.open("B");
    input(b, o, "L0", "START x one y two");
    b.flush(o);
    b.answer(b.arrive(o));
    clip(b, a, "cut", "L0", " two");
    input(b, a, "L0", "x one y");
    const n = enter(b, a, "L0");
    input(b, a, n, " two");
    paste(b, a, n, " two");
    b.flush(a);
    const refused = b.arrive(a);
    assert.ok((refused.out.data as WriteAnswer).results.every((r) => r.group_failed));
    b.answer(refused);
    b.flush(a);
    assert.deepEqual(opsOf(a).map((o) => o.id), ["L0", n]);
    b.settle();
    assert.deepEqual(b.serverTexts().slice(0, 2), [["L0", "START x one y"], [n, " two"]]);
    assert.deepEqual(kinds(a), []);
  });

  it("6. a refused group that overlaps cancels the move and keeps the moved text in the notice", () => {
    const b = createBench([["L0", "x one y two"]]);
    const a = b.open("A"), o = b.open("B");
    input(b, o, "L0", "x one y TWO");
    b.flush(o);
    b.answer(b.arrive(o));
    clip(b, a, "cut", "L0", " two");
    input(b, a, "L0", "x one y");
    const n = enter(b, a, "L0");
    input(b, a, n, " two");
    paste(b, a, n, " two");
    b.flush(a);
    b.answer(b.arrive(a));
    assert.deepEqual(kinds(a), ["move-refused"]);
    assert.ok(a.notices[0].text.includes("two"));
    converged(b);
  });

  it("7. an overlap on the destination from a broadcast cancels the move", () => {
    const b = createBench([["L0", "src text"], ["L1", "dst z"]]);
    const a = b.open("A"), o = b.open("B");
    clip(b, a, "cut", "L0", " text");
    input(b, a, "L0", "src");
    input(b, a, "L1", "dst z text");
    paste(b, a, "L1", " text");
    input(b, o, "L1", "dst q");
    b.flush(o);
    b.answer(b.arrive(o));
    b.deliver(a);
    assert.ok(kinds(a).includes("move-refused"));
    assert.equal(b.text(a, "L0"), "src text", "the source shows the server again");
  });

  it("10. an unpasted cut is saved as an ordinary edit after 15 s, with no notice", () => {
    const b = createBench([["L0", "keep cut"]]);
    const a = b.open("A");
    clip(b, a, "cut", "L0", " cut");
    input(b, a, "L0", "keep");
    assert.equal(a.timer, b.now + 300);
    b.flush(a);
    assert.equal(a.timer, UNPASTED_CUT_MS, "the next wake-up is the cut's deadline");
    b.flush(a);
    assert.deepEqual(opsOf(a).map((o) => [o.op, o.id, o.base, o.group ?? null]), [["put", "L0", tokenOf(val("keep cut")), null]]);
    b.settle();
    assert.deepEqual(b.serverTexts(), [["L0", "keep"]]);
    assert.deepEqual(kinds(a), []);
  });

  it("10. a paste after the cut was saved is a plain paste", () => {
    const b = createBench([["L0", "keep cut"], ["L1", "dst"]]);
    const a = b.open("A");
    clip(b, a, "cut", "L0", " cut");
    input(b, a, "L0", "keep");
    clip(b, a, "copy", "L1", "dst");
    input(b, a, "L1", "dst cut");
    paste(b, a, "L1", " cut");
    b.flush(a);
    assert.ok(opsOf(a).every((o) => !o.group));
  });

  it("12. a trashed meeting (412/404) stops writing and keeps unsaved lines and open cut text", () => {
    const b = createBench([["L0", "keep cut"], ["L1", "one"]]);
    const a = b.open("A");
    input(b, a, "L1", "one [A001]");
    clip(b, a, "cut", "L0", " cut");
    input(b, a, "L0", "keep");
    b.flush(a);
    b.server.srv.gone = true;
    const fx = b.answer(b.arrive(a));
    assert.equal(fx.gone, true);
    assert.equal(a.sync.gone, true);
    assert.deepEqual([...a.kept].map(([k, t]) => [k.replace(/^.*:moved$/, "moved"), t]).sort(), [["L0", "keep"], ["L1", "one [A001]"], ["moved", " cut"]]);
    input(b, a, "L1", "one [A001] more");
    b.flush(a);
    assert.equal(a.outbox.length, 0, "no more writes");
    assert.equal(a.retries.length, 0, "and no retry loop");
  });
});

describe("memo sync wire handling", () => {
  it("retries a lost write with the same write ids, backing off from 1 s to 10 s", () => {
    const b = createBench([["L0", "zero"]]);
    const a = b.open("A");
    input(b, a, "L0", "zero!");
    b.flush(a);
    const delays: number[] = [];
    let post = a.outbox.shift()!;
    for (let i = 0; i < 6; i++) {
      b.step(a, { t: "writeFailed", post });
      const r = a.retries.shift()!;
      delays.push(r.delay);
      assert.deepEqual(r.post.body, post.body);
      post = r.post;
    }
    assert.deepEqual(delays, [1000, 2000, 4000, 8000, 10000, 10000]);
  });

  it("an invalid line is not resent until it is edited again", () => {
    const b = createBench([["L0", "zero"]]);
    const a = b.open("A");
    input(b, a, "L0", "x".repeat(5001));
    b.settle();
    assert.ok(unsavedMemo(a.sync).some((k) => k.id === "L0"), "the refused text still counts as unsaved");
    input(b, a, "L0", "short");
    b.settle();
    assert.deepEqual(b.serverTexts(), [["L0", "short"]]);
  });

  it("reads again a second after a failed read", () => {
    const b = createBench([["L0", "zero"]]);
    const a = b.open("A", new Map(), false);
    assert.equal(b.step(a, { t: "readFailed" }).read, 1000);
  });

  it("an empty meeting gets one local empty line to type into", () => {
    const b = createBench([]);
    const a = b.open("A");
    assert.equal(screenLines(a.sync).length, 1);
    input(b, a, a.sync.order[0], "first [A001]");
    b.settle();
    assert.deepEqual(b.serverTexts().map(([, t]) => t), ["first [A001]"]);
  });

  it("lineBusy holds while a line is changed or sending; memoSettled once all is confirmed", () => {
    const b = createBench([["L0", "zero"]]);
    const a = b.open("A");
    assert.equal(lineBusy(a.sync, "L0"), false);
    input(b, a, "L0", "zero!");
    assert.equal(lineBusy(a.sync, "L0"), true);
    b.flush(a);
    const f = b.arrive(a);
    assert.equal(lineBusy(a.sync, "L0"), true);
    assert.equal(memoSettled(a.sync), false);
    b.answer(f);
    assert.equal(lineBusy(a.sync, "L0"), false);
    assert.equal(memoSettled(a.sync), true);
  });

  it("a large flush keeps each move group whole across bodies", () => {
    const big = "가".repeat(4000);
    const init: [string, string][] = [["A", "anchor"], ["S", "cargo-one"], ["T", "cargo-two"],
      ["B0", big], ["B1", big], ["B2", big], ["B3", big], ["B4", big], ["B5", big]];
    const b = createBench(init);
    const a = b.open("A");
    const d = enter(b, a, "A");
    const e = enter(b, a, d);
    clip(b, a, "cut", "S", "cargo-one");
    input(b, a, "S", "");
    paste(b, a, d, "cargo-one");
    input(b, a, d, "cargo-one");
    clip(b, a, "cut", "T", "cargo-two");
    input(b, a, "T", "");
    paste(b, a, e, "cargo-two");
    input(b, a, e, "cargo-two");
    for (const id of ["B0", "B1", "B2", "B3", "B4", "B5"]) input(b, a, id, `${big}나`);
    b.flush(a);
    assert.equal(a.outbox.length, 1, "a serial batch sends one body per flush");
    assert.ok(a.sync.active, "the serial slot holds the batch until its answer");
    const seen: MemoOp[][] = [];
    for (let i = 0; i < 30 && (a.outbox.length || a.timer !== null || b.screens.some((x) => x.outbox.length)); i++) {
      while (a.outbox.length) {
        const f = b.arrive(a);
        assert.equal(f.out.status, 200);
        seen.push(f.post.body.memo_lines);
        b.answer(f);
        b.deliver(a);
      }
      if (a.timer !== null) b.flush(a);
    }
    assert.ok(seen.length > 1, "the remainder follows on acknowledgement");
    const flat = seen.flat();
    for (const id of ["S", "T", d, e]) assert.ok(flat.some((o) => o.id === id), `${id} survives chunking`);
    const gidOf = new Map<string, string>();
    for (const ops of seen) for (const o of ops) if (o.group) gidOf.set(o.id, o.group);
    for (const ops of seen) {
      const groups = new Set(ops.map((o) => o.group).filter((g): g is string => !!g));
      for (const g of groups) {
        const want = [...gidOf].filter(([, gg]) => gg === g).map(([id]) => id);
        assert.deepEqual(ops.filter((o) => o.group === g).map((o) => o.id).sort(), want.sort(), "a group stays in one body");
      }
    }
    assert.ok(b.serverTexts().some(([, t]) => t === "cargo-one"), "first cargo lands");
    assert.ok(b.serverTexts().some(([, t]) => t === "cargo-two"), "second cargo lands");
  });

  it("chunks a large flush into bodies under 60 KB without splitting a group", () => {
    const big = "가".repeat(4000);
    const ops: MemoOp[] = Array.from({ length: 12 }, (_, i) => ({ op: "put", id: `b${i}`, base: null, value: val(big), write: `w${i}`, ...(i >= 4 && i < 8 ? { group: "g" } : {}) }));
    const bodies = chunkOps(SID, ops);
    assert.ok(bodies.length > 1);
    for (const body of bodies) assert.ok(utf8(body) <= BODY_MAX_BYTES, `${utf8(body)} bytes`);
    const holding = bodies.filter((body) => body.memo_lines.some((o) => o.group === "g"));
    assert.equal(holding.length, 1);
    assert.equal(holding[0].memo_lines.filter((o) => o.group === "g").length, 4);
    assert.deepEqual(bodies.flatMap((x) => x.memo_lines.map((o) => o.id)), ops.map((o) => o.id));
    const capped = chunkOps(SID, ops, BODY_MAX_BYTES, BODY_MAX_BYTES);
    assert.ok(capped.reduce((n, x) => n + utf8(x), 0) <= BODY_MAX_BYTES, "keepalive bodies stay within the total");
  });
});

describe("memo input range: each edit shape and a concurrent append both survive", () => {
  const cases: [string, string, string, Splice?][] = [
    ["end insert", "회의 메모 줄", "회의 메모 줄 끝[A001]"],
    ["middle insert", "회의 메모 줄", "회의 [A001]메모 줄"],
    ["front insert", "회의 메모 줄", "[A001]회의 메모 줄"],
    ["selection replace", "회의 메모 줄", "회의 [A001] 줄", { index: 3, remove: 2, insert: "[A001]" }],
    ["multi-line paste", "회의 메모 줄", "회의 가[A001]\n나[A002]\n메모 줄"],
    ["paste over selection", "회의 메모 줄", "회[A001]\n[A002]모 줄", { index: 1, remove: 3, insert: "[A001]\n[A002]" }],
    ["cut and move in one line", "하나 둘 셋", "둘 하나  셋"],
    ["clear all", "회의 메모 줄", ""],
    ["emoji and surrogates", "회의 👍 메모 줄", "회의 👍[A001]👍 메모 줄"],
  ];
  for (const [name, start, mine, splice] of cases) {
    it(name, () => {
      const b = createBench([["L0", `${start} 끝말`]]);
      const a = b.open("A"), o = b.open("B");
      input(b, o, "L0", `${start} 끝말[B001]`);
      b.flush(o);
      b.answer(b.arrive(o));
      input(b, a, "L0", `${mine} 끝말`, splice);
      b.settle();
      converged(b);
      const server = b.serverTexts()[0][1];
      assert.deepEqual(kinds(a), [], "both edits merge");
      assert.ok(server.includes("[B001]"), server);
      for (const m of mine.match(/\[A\d{3}\]/g) ?? []) assert.ok(server.includes(m), server);
    });
  }

  it("Hangul composition across a remote change", () => {
    const b = createBench([["L0", "회의"]]);
    const a = b.open("A"), o = b.open("B");
    b.step(a, { t: "compose", id: "L0", on: true });
    for (const t of ["회의 ㅁ", "회의 메", "회의 멤", "회의 메모"]) input(b, a, "L0", t);
    input(b, o, "L0", "[B001]회의");
    b.flush(o);
    b.answer(b.arrive(o));
    b.deliver(a);
    assert.equal(b.text(a, "L0"), "회의 메모");
    b.step(a, { t: "compose", id: "L0", on: false });
    b.settle();
    assert.deepEqual(b.serverTexts(), [["L0", "[B001]회의 메모"]]);
    converged(b);
  });
});

describe("memo carry from the device (spec §7.4)", () => {
  const v = (text: string) => val(text);
  const srv = (id: string, text: string): SnapLine => ({ id, value: v(text), token: tokenOf(v(text)), rev: 1 });
  it("adds new lines after their neighbour, overwrites only unchanged server lines, deletes only unchanged ones", () => {
    const server = [srv("a", "one"), srv("b", "two by peer"), srv("c", "three"), srv("d", "four")];
    const sent = [{ id: "a", value: v("one") }, { id: "b", value: v("two") }, { id: "c", value: v("three") }, { id: "d", value: v("four") }];
    const now = [{ id: "a", value: v("one edited") }, { id: "n", value: v("new") }, { id: "b", value: v("two") }, { id: "d", value: v("four") }];
    const { ops, kept } = carryMemo(server, sent, now, "carry");
    assert.deepEqual(ops.map((o) => [o.op, o.id, o.base, o.op === "put" ? o.value.text : null, o.op === "put" ? o.after : undefined]), [
      ["put", "a", tokenOf(v("one")), "one edited", undefined],
      ["put", "n", null, "new", "a"],
      ["del", "c", tokenOf(v("three")), null, undefined],
    ]);
    assert.deepEqual(kept, []);
  });
  it("merges a line both sides changed, or keeps it aside when they overlap", () => {
    const server = [srv("a", "one two by peer"), srv("b", "bass")];
    const sent = [{ id: "a", value: v("one two") }, { id: "b", value: v("base") }];
    const now = [{ id: "a", value: v("ONE two") }, { id: "b", value: v("base!") }];
    const { ops, kept } = carryMemo(server, sent, now, "carry");
    assert.deepEqual(ops.map((o) => [o.id, o.op === "put" ? o.value.text : null]), [["a", "ONE two by peer"]]);
    assert.deepEqual(kept, [{ id: "b", text: "base!" }]);
  });
  it("does not revive a line deleted on the server; keeps it aside when edited here", () => {
    const sent = [{ id: "a", value: v("one") }, { id: "b", value: v("two") }];
    const { ops, kept } = carryMemo([], sent, [{ id: "a", value: v("one") }, { id: "b", value: v("two!") }], "carry");
    assert.deepEqual(ops, []);
    assert.deepEqual(kept, [{ id: "b", text: "two!" }]);
  });
});

describe("memo size with 500 lines (spec §9)", () => {
  const lines: [string, string][] = Array.from({ length: 500 }, (_, i) => [`L${i}`, `회의 메모 ${i}번 줄: 예산 검토와 다음 일정 확인 [I${String(i % 1000).padStart(3, "0")}]`]);
  it("one keystroke save is at most 2 KB; six lines typed within 300 ms go in one body of at most 2 KB", () => {
    const b = createBench(lines);
    const a = b.open("A");
    input(b, a, "L40", `${b.text(a, "L40")}가`);
    b.flush(a);
    const one = utf8(a.outbox[0].body);
    b.settle();
    for (const i of [1, 37, 74, 111, 148, 185]) input(b, a, `L${i}`, `${b.text(a, `L${i}`)}가`);
    b.flush(a);
    assert.equal(a.outbox.length, 1);
    const six = utf8(a.outbox[0].body);
    const read = utf8(b.server.read("rev0").data);
    console.log(`memo size: one key ${one} B, six lines ${six} B, reconnect read ${read} B`);
    assert.ok(one <= 2048 && six <= 2048);
  });
  it("a keystroke-sized edit keeps the meta it was stamped with", () => {
    const b = createBench(lines);
    const a = b.open("A");
    const n = enter(b, a, "L0");
    input(b, a, n, "새 줄");
    assert.deepEqual(a.sync.lines.get(n)!.meta, META0);
  });
});

describe("memo fixed packet (design B base plus A replay)", () => {
  const interleaved = (b: Bench) => {
    const a = b.open("A");
    const x = enter(b, a, "A");
    input(b, a, x, "left cargo");
    const mid = enter(b, a, x);
    input(b, a, mid, "intermediate");
    const y = enter(b, a, mid);
    b.step(a, { t: "clip", kind: "cut", id: x, text: "cargo" });
    input(b, a, x, "left ");
    b.step(a, { t: "paste", id: y, text: "cargo" });
    input(b, a, y, "cargo");
    return { a, x, mid, y };
  };

  it("F1 unconfirmed copy waits for I/O without an expired timer loop", () => {
    const b = createBench([["A", "copy me"], ["B", "target"]]);
    const a = b.open("A");
    clip(b, a, "copy", "A", "copy me");
    input(b, a, "B", "target copy me");
    paste(b, a, "B", "copy me");
    b.flush(a);
    assert.ok(a.outbox.length > 0);
    const post = a.outbox.shift()!;
    b.step(a, { t: "writeFailed", post });
    for (let now = 15000; now < 15005; now++) {
      b.wait(1);
      const fx = b.step(a, { t: "tick" });
      assert.ok(fx.timer === null || fx.timer > now, `waits for I/O at ${now}, got ${fx.timer}`);
      assert.equal(fx.send.length, 0);
    }
    assert.equal(memoSettled(a.sync), false);
  });

  it("F2 a line between move members does not deadlock the batch", () => {
    const b = createBench([["A", "anchor"], ["Z", "tail"]]);
    const { a } = interleaved(b);
    let posts = 0;
    for (let i = 0; i < 10; i++) {
      b.wait(300);
      posts += b.step(a, { t: "tick" }).send.length;
    }
    assert.ok(posts > 0, "some complete dependency-safe batch is sendable");
  });

  it("F3 keepalive preserves order separated by unrelated new lines", () => {
    const b = createBench([["A", "anchor"], ["Z", "tail"]]);
    const { a } = interleaved(b);
    const expected = [...a.sync.order];
    b.step(a, { t: "leave" });
    assert.ok(a.outbox.length > 0);
    for (const p of a.outbox.splice(0)) assert.equal(b.server.post(p.body, b.server.srv.revision).status, 200);
    const actual = (b.server.read(b.server.srv.revision).data as { memo_lines: SnapLine[] }).memo_lines.map((l) => l.id);
    assert.deepEqual(actual, expected);
  });

  it("independent group refusal still saves the unrelated line before the tail", () => {
    const b = createBench([["A", "anchor"], ["Z", "tail"]]);
    const { a, x, mid, y } = interleaved(b);
    input(b, a, x, "x".repeat(5001));
    b.flush(a);
    assert.ok(a.outbox.length > 0, "interleaved batch sends despite refusal risk");
    const flight = b.arrive(a);
    assert.equal(flight.out.status, 200);
    const byId = new Map((flight.out.data as WriteAnswer).results.map((r) => [r.id, r]));
    assert.equal(byId.get(mid)?.status, "ok");
    assert.equal(byId.get(x)?.status, "invalid");
    assert.ok(byId.get(y)?.group_failed || byId.get(y)?.status === "pending");
    b.answer(flight);
    b.deliver(a);
    const ids = b.serverTexts().map(([id]) => id);
    assert.ok(ids.includes(mid), "unrelated line lands");
    assert.ok(ids.indexOf(mid) < ids.indexOf("Z"), "unrelated line stays before the tail");
    assert.ok(!ids.includes(x) && !ids.includes(y), "refused group members do not land");
  });

  it("leave with inflight X saves latest X/Y in both arrival orders", () => {
    for (const order of ["old-first", "fresh-first"] as const) {
      const bb = createBench([["A", "anchor"], ["Z", "tail"]]);
      const a = bb.open("A");
      const x = enter(bb, a, "A");
      input(bb, a, x, "x");
      bb.flush(a);
      assert.equal(a.outbox.length, 1);
      const active = a.outbox.shift()!;
      const y = enter(bb, a, x);
      input(bb, a, y, "y");
      bb.step(a, { t: "leave" });
      assert.ok(a.outbox.length > 0);
      const fresh = a.outbox.shift()!;
      assert.notDeepEqual(fresh.body, active.body);
      const bodies = order === "old-first" ? [active.body, fresh.body] : [fresh.body, active.body];
      for (const body of bodies) assert.equal(bb.server.post(body, bb.server.srv.revision).status, 200);
      const ids = (bb.server.read(bb.server.srv.revision).data as { memo_lines: SnapLine[] }).memo_lines.map((l) => l.id);
      assert.deepEqual(ids, ["A", x, y, "Z"], order);
    }
  });

  it("leave closure includes a live successor even when the new line does not reference it", () => {
    const b = createBench([["A", "anchor"], ["Z", "tail"]]);
    const a = b.open("A");
    const x = enter(b, a, "A");
    input(b, a, x, "x");
    const w = enter(b, a, x);
    input(b, a, w, "w");
    b.flush(a);
    assert.equal(a.outbox.length, 1);
    const active = a.outbox.shift()!;
    const y = enter(b, a, x);
    input(b, a, y, "y");
    assert.deepEqual(a.sync.order, ["A", x, y, w, "Z"]);
    b.step(a, { t: "leave" });
    assert.ok(a.outbox.length > 0);
    const fresh = a.outbox.shift()!;
    const freshIds = fresh.body.memo_lines.map((o) => o.id);
    assert.ok(freshIds.includes(w), "successor W stays in the atomic snapshot");
    assert.ok(freshIds.includes(x) && freshIds.includes(y));
    for (const body of [active.body, fresh.body]) assert.equal(b.server.post(body, b.server.srv.revision).status, 200);
    const ids = (b.server.read(b.server.srv.revision).data as { memo_lines: SnapLine[] }).memo_lines.map((l) => l.id);
    assert.deepEqual(ids, ["A", x, y, w, "Z"]);
  });

  it("unknown-base selfPending delete retains its closure while unrelated work sends", () => {
    const b = createBench([["A", "anchor"], ["K", "keep"], ["Z", "tail"]]);
    const a = b.open("A");
    const x = enter(b, a, "A");
    input(b, a, x, "x");
    b.flush(a);
    assert.equal(a.outbox.length, 1);
    const active = a.outbox.shift()!;
    input(b, a, x, "");
    b.step(a, { t: "remove", id: x });
    assert.ok(a.sync.localDel.has(x), "fresh create removed into selfPending");
    input(b, a, "K", "keep!");
    b.step(a, { t: "leave" });
    assert.ok(a.outbox.length > 0);
    const fresh = a.outbox.shift()!;
    const freshIds = fresh.body.memo_lines.map((o) => o.id);
    assert.ok(freshIds.includes("K"), "unrelated edit still sends");
    assert.ok(!freshIds.includes(x), "unsafe selfPending closure is retained, not invented");
    for (const body of [active.body, fresh.body]) assert.equal(b.server.post(body, b.server.srv.revision).status, 200);
    assert.ok(b.serverTexts().some(([id, t]) => id === "K" && t === "keep!"));
  });
});

describe("memo planner measures actual write IDs", () => {
  it("four 4936-char rows under a 16-char prefix emit fitting bodies and converge after ACKs", () => {
    let n = 0;
    const s = openMemoSync({
      sid: "synthetic-review",
      prefix: "mmk123456789abcd",
      newLineId: () => `b00000000-0000-4000-8000-${String(++n).padStart(12, "0")}`,
      stamp: () => ({ ...META0 }),
    });
    const server = createMemoServer([]);
    const at = (e: MemoInput, now = 0) => stepMemo(s, { ...e, now });
    at({ t: "loaded", snap: { memo_rev: 0, memo_lines: [] } });
    let id = s.order[0];
    const texts: string[] = [];
    for (let i = 0; i < 4; i++) {
      if (i) id = at({ t: "enter", after: id }).focus!;
      const text = "가".repeat(4936);
      texts.push(text);
      at({ t: "input", id, text });
    }
    const sent: MemoOp[] = [];
    let now = 300;
    for (let round = 0; round < 20 && !memoSettled(s); round++) {
      const fx = at({ t: "tick" }, now);
      for (const post of fx.send) {
        const size = utf8(post.body);
        assert.ok(size > 0 && size <= BODY_MAX_BYTES, `${size} bytes`);
        sent.push(...post.body.memo_lines);
        const out = server.post(post.body, server.srv.revision);
        assert.equal(out.status, 200, JSON.stringify(out.data).slice(0, 200));
        at({ t: "written", post, answer: out.data as WriteAnswer }, now);
      }
      now = fx.timer !== null && fx.timer > now ? fx.timer : now + 1;
    }
    assert.ok(memoSettled(s), "remaining rows send after the first ACK instead of stalling");
    assert.equal(new Set(sent.map((o) => o.id)).size, 4, "every row is emitted exactly once");
    for (const text of texts) assert.ok(sent.some((o) => o.op === "put" && o.value.text === text));
    assert.deepEqual(server.blocks().map((b) => b.text).sort(), [...texts].sort());
  });
});

describe("memo stale group authority", () => {
  it("newer source broadcast survives an older failed move response", () => {
    const b = createBench([["S", "cargo"], ["D", "tail"]]);
    const a = b.open("A");
    b.step(a, { t: "clip", kind: "cut", id: "S", text: "cargo" });
    b.step(a, { t: "input", id: "S", text: "" });
    b.step(a, { t: "remove", id: "S" });
    b.step(a, { t: "input", id: "D", text: "tailcargo" });
    b.step(a, { t: "paste", id: "D", text: "cargo" });
    b.flush(a);
    assert.equal(a.outbox.length, 1);
    const external = (text: string, write: string) => {
      const l = b.server.srv.lines.get("S")!;
      const r = b.server.post({ session_id: SID, memo_lines: [{ op: "put", id: "S", base: l.token, value: { ...META0, text }, write }] }, b.server.srv.revision);
      assert.equal(r.status, 200);
    };
    external("source middle", "foreign1");
    const f = b.arrive(a);
    assert.ok((f.out.data as WriteAnswer).results.some((r) => r.group_failed));
    external("source newest", "foreign2");
    b.deliver(a);
    assert.equal(a.sync.localDel.get("S")!.line.text, "source newest");
    b.answer(f);
    assert.equal(b.text(a, "S"), "source newest", "a stale failed move must preserve the newer authoritative source");
  });
});

describe("memo leave carries in-flight newer text", () => {
  it("a dirty line whose older text is still in flight leaves with the newer text", () => {
    const b = createBench([["L0", "v0"]]);
    const a = b.open("A");
    input(b, a, "L0", "v1");
    b.flush(a);
    assert.equal(a.outbox.length, 1, "the first write is in flight");
    input(b, a, "L0", "v2");
    b.step(a, { t: "leave" });
    const keepalive = a.outbox.at(-1)!;
    assert.equal(keepalive.keepalive, true, "the close sends a keepalive post");
    assert.ok(
      keepalive.body.memo_lines.some((o) => o.op === "put" && o.id === "L0" && o.value.text === "v2"),
      "the leave carries the newer text instead of dropping it with the closed page",
    );
  });
});

describe("memo move unit availability", () => {
  it("a pasted destination still sends when its cut source left no line and no delete", () => {
    const b = createBench([["L0", "seed"], ["L1", "keep"]]);
    const a = b.open("A");
    const n = enter(b, a, "L0");
    input(b, a, n, "cargo [A001]");
    clip(b, a, "cut", n, "cargo [A001]");
    input(b, a, n, "");
    remove(b, a, n);
    const m = enter(b, a, "L0");
    input(b, a, m, "cargo [A001]");
    paste(b, a, m, "cargo [A001]");
    input(b, a, m, "cargo [A001] more");
    b.flush(a);
    const ops = opsOf(a);
    assert.ok(ops.some((o) => o.op === "put" && o.id === m), "the destination sends instead of stalling on its missing source");
    b.answer(b.arrive(a));
    b.settle();
    converged(b);
    assert.ok(b.serverTexts().some(([, t]) => t === "cargo [A001] more"));
  });
});
