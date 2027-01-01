// 공동 편집 순수 함수 시험(node --test). 실제 Yjs로 두 사람의 동시 편집이 합쳐지는지 확인한다.
import assert from "node:assert/strict";
import { test } from "node:test";
import * as Y from "yjs";
import {
  TEXT_KEY, applyLocalText, coeditorsLine, diffSplice, fromB64, keepSelection, openShared, toB64,
} from "./coedit-core.ts";
import { SeqTracker } from "./coedit-core.ts";
import { __editTest, editOp, editStore, setComposing } from "./edit-store.ts";
import { liveStore, startLive } from "../../lib/live.ts";
import { wsStore } from "./workspace-store.ts";

test("diffSplice finds the single changed middle", () => {
  assert.deepEqual(diffSplice("회의 안건", "회의 주요 안건"), { index: 3, remove: 0, insert: "주요 " });
  assert.deepEqual(diffSplice("abcdef", "abXYef"), { index: 2, remove: 2, insert: "XY" });
  assert.deepEqual(diffSplice("same", "same"), { index: 4, remove: 0, insert: "" });
  assert.deepEqual(diffSplice("", "new"), { index: 0, remove: 0, insert: "new" });
});

test("diffSplice does not split a surrogate pair", () => {
  const s = diffSplice("a😀b", "a😃b");
  assert.equal(s.index, 1);
  assert.equal(s.insert, "😃");
});

test("two people typing at once in different places both survive", () => {
  const base = openShared([], true, "# 주간 회의\n\n- 예산\n- 일정\n");
  const updates = [base.seedUpdate!];
  const a = openShared(updates, false, "").doc;
  const b = openShared(updates, false, "").doc;
  const fromA: Uint8Array[] = [];
  const fromB: Uint8Array[] = [];
  a.on("update", (u: Uint8Array, origin: unknown) => { if (origin !== "remote") fromA.push(u); });
  b.on("update", (u: Uint8Array, origin: unknown) => { if (origin !== "remote") fromB.push(u); });
  applyLocalText(a, "# 주간 회의\n\n- 예산 확정\n- 일정\n");
  applyLocalText(b, "# 주간 회의\n\n- 예산\n- 일정 변경\n");
  for (const u of fromA) Y.applyUpdate(b, u, "remote");
  for (const u of fromB) Y.applyUpdate(a, u, "remote");
  const want = "# 주간 회의\n\n- 예산 확정\n- 일정 변경\n";
  assert.equal(a.getText(TEXT_KEY).toString(), want);
  assert.equal(b.getText(TEXT_KEY).toString(), want);
});

test("only the seeding screen fills an empty document; others wait for its update", () => {
  const first = openShared([], true, "원문");
  assert.ok(first.seedUpdate);
  const second = openShared([], false, "원문");
  assert.equal(second.seedUpdate, null);
  assert.equal(second.doc.getText(TEXT_KEY).toString(), "");
  Y.applyUpdate(second.doc, fromB64(first.seedUpdate!), "remote");
  assert.equal(second.doc.getText(TEXT_KEY).toString(), "원문");
});

test("replaying the same update twice changes nothing (rejoin after a drop is safe)", () => {
  const { doc, seedUpdate } = openShared([], true, "본문");
  Y.applyUpdate(doc, fromB64(seedUpdate!), "remote");
  Y.applyUpdate(doc, Y.encodeStateAsUpdate(doc), "remote");
  assert.equal(doc.getText(TEXT_KEY).toString(), "본문");
});

test("base64 round trip of a large update", () => {
  const { seedUpdate } = openShared([], true, "가".repeat(100000));
  const doc = openShared([seedUpdate!], false, "").doc;
  assert.equal(doc.getText(TEXT_KEY).length, 100000);
  assert.equal(toB64(fromB64(seedUpdate!)), seedUpdate);
});

test("my cursor stays on the same words when someone types before it", () => {
  const { doc } = openShared([], true, "안건 하나\n안건 둘");
  const remote = new Y.Doc();
  Y.applyUpdate(remote, Y.encodeStateAsUpdate(doc));
  const sv = Y.encodeStateVector(remote);
  remote.getText(TEXT_KEY).insert(0, "머리말\n");
  const update = Y.encodeStateAsUpdate(remote, sv);
  const at = "안건 하나\n".length;
  const sel = keepSelection(doc, { start: at, end: at + 2 }, () => Y.applyUpdate(doc, update, "remote"));
  const text = doc.getText(TEXT_KEY).toString();
  assert.equal(text.slice(sel.start, sel.end), "안건");
  assert.equal(sel.start, "머리말\n안건 하나\n".length);
});

test("compact waits for the contiguous prefix, not the maximum seq (reordered relay)", () => {
  for (const room of ["minutes"]) {
    const seqs = new SeqTracker();
    seqs.reset(0, 5); // log holds seq 0..4, next is 5
    seqs.add(6); // own update at seq 6 via edit.ack (A local)
    seqs.add(7); // C's update at seq 7 arrives before B's relay at seq 5
    assert.equal(seqs.applied, 4, room);
    const n = 7; // compact asks to cover seq < 7
    assert.ok(seqs.applied < n - 1, `${room} must not answer yet`);
    seqs.add(5); // B's delayed relay finally arrives
    assert.equal(seqs.applied, 7, room);
    assert.ok(seqs.applied >= n - 1, `${room} may answer now`);
  }
});

test("a lone editor completes the boundary from its own acks", () => {
  // Empty room: edit.state carries no updates, so the prefix ends at -1. Every local
  // update used to leave it there (no remote edit.update ever arrives); edit.ack moves it.
  const seqs = new SeqTracker();
  seqs.reset(0, 0);
  assert.equal(seqs.applied, -1);
  for (const seq of [0, 1, 2]) seqs.add(seq);
  assert.equal(seqs.applied, 2);
  assert.ok(seqs.applied >= 3 - 1);
});

test("composition-held updates do not count until they reach the document", () => {
  const seqs = new SeqTracker();
  seqs.reset(0, 2); // seq 0..1 in the document
  // seq 2 arrives while composing: held outside the document, so it must not advance the prefix.
  assert.equal(seqs.applied, 1);
  seqs.add(3); // next update arrives first (out of order) and is also held
  assert.equal(seqs.applied, 1);
  seqs.add(2); // composition ends: held updates reach the document together
  assert.equal(seqs.applied, 3);
});

test("zero, negative and extremely large seqs never complete a boundary", () => {
  const seqs = new SeqTracker();
  seqs.reset(0, 0);
  seqs.add(0);
  assert.equal(seqs.applied, 0);
  seqs.add(-3);
  seqs.add(0);
  assert.equal(seqs.applied, 0);
  seqs.add(10 ** 18); // far-future boundary guess: buffered, prefix unchanged
  assert.equal(seqs.applied, 0);
  seqs.add(1);
  assert.equal(seqs.applied, 1);
});

test("co-editor line leaves me out", () => {
  assert.equal(coeditorsLine(["Demo Kim"], "Demo Kim"), "");
  assert.match(coeditorsLine(["Demo Kim", "Lee Ana"], "Demo Kim"), /^Lee Ana님과 함께 고치는 중/);
});

test("real room handlers resume pending compaction after composition", async (t) => {
  // Only the transport and browser scheduling are fake; messages reach the real room listeners.
  class RoomSocket {
    static OPEN = 1;
    static CONNECTING = 0;
    static current: RoomSocket;
    readyState = 1;
    onopen: (() => void) | null = null;
    onmessage: ((ev: { data: string }) => void) | null = null;
    onclose: (() => void) | null = null;
    sent: Record<string, any>[] = [];
    constructor() { RoomSocket.current = this; }
    send(data: string): void { this.sent.push(JSON.parse(data)); }
    emit(msg: Record<string, unknown>): void { this.onmessage?.({ data: JSON.stringify(msg) }); }
  }
  const globals = ["window", "document", "location", "WebSocket", "HTMLTextAreaElement"] as const;
  const descriptors = globals.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));
  const timers = new Map<number, { fn: () => void; delay: number }>();
  let timerId = 0;
  const flushDeferred = () => {
    for (const [id, { fn, delay }] of [...timers]) {
      if (delay !== 0) continue;
      timers.delete(id);
      fn();
    }
  };
  const browser: Record<typeof globals[number], unknown> = {
    window: {
      setTimeout: (fn: () => void, delay = 0) => { timers.set(++timerId, { fn, delay }); return timerId; },
      clearTimeout: (id: number) => { timers.delete(id); },
      addEventListener: () => {},
    },
    document: { getElementById: () => null, activeElement: null, addEventListener: () => {} },
    location: { protocol: "https:", host: "team.example.com" },
    WebSocket: RoomSocket,
    HTMLTextAreaElement: class {},
  };
  try {
    for (const key of globals) Object.defineProperty(globalThis, key, { configurable: true, value: browser[key] });
    t.mock.method(globalThis, "fetch", async () => Response.json({ ok: true, html: "", errors: [] }));
    editOp();
    startLive();
    const socket = RoomSocket.current;
    socket.onopen?.();
    const openRoom = async (kind: "minutes", sid: string) => {
      const remote = openShared([], true, "Draft").doc;
      const seed = toB64(Y.encodeStateAsUpdate(remote));
      wsStore().set({ sid, currentVersion: 1, currentMinutesRaw: "Draft" });
      await editOp().start();
      const emit = (msg: Record<string, unknown>) => socket.emit({ sid, doc: kind, ...msg });
      return {
        remote, seed, emit,
        state: (updates = [seed], seq = 0) => emit({ t: "edit.state", base: 1, updates, seed: false, seq }),
        composing: (on: boolean) => setComposing(on),
        text: () => editStore().get().text,
        local: (text: string) => { editOp().setText(text); },
        changeRemote: (text: string) => {
          const before = Y.encodeStateVector(remote);
          applyLocalText(remote, text);
          return toB64(Y.encodeStateAsUpdate(remote, before));
        },
        acceptOwn: (seq: number) => {
          const own = socket.sent.filter((m) => m.t === "edit.update" && m.sid === sid && (m.doc ?? "minutes") === kind).at(-1)!;
          assert.ok(own, "acknowledge bytes from the real room sender");
          Y.applyUpdate(remote, fromB64(own.u));
          emit({ t: "edit.ack", seq });
        },
        snapshots: () => socket.sent.filter((m) => m.t === "edit.snapshot" && m.sid === sid && (m.doc ?? "minutes") === kind),
        close: async () => { editOp().cancel(); },
      };
    };
    const restoredText = (_kind: "minutes", snapshot: Record<string, any>) => {
      const restored = new Y.Doc();
      try {
        Y.applyUpdate(restored, fromB64(snapshot.u));
        return restored.getText(TEXT_KEY).toString();
      } finally { restored.destroy(); }
    };
    for (const kind of ["minutes"] as const) {
      for (const scenario of ["empty hold", "held remote", "final input", "restart composition", "close room", "sequence gap"]) {
        await t.test(`${kind}: ${scenario}`, async () => {
          const sid = `compact-${kind}`;
          const remote = openShared([], true, "Draft").doc;
          const seed = toB64(Y.encodeStateAsUpdate(remote));
          let closed = false;
          socket.sent = [];
          timers.clear();
          __editTest.reset();
          editStore().set({ open: true, shared: true, sid, base: 1, original: "Draft", text: "Draft" });
          const composing = (on: boolean) => setComposing(on);
          const update = (text: string) => { editOp().setText(text); };
          const close = async () => {
            editOp().cancel();
            closed = true;
          };
          const emit = (msg: Record<string, unknown>) => socket.emit({ sid, doc: kind, ...msg });
          const snapshots = () => socket.sent.filter((m) => m.t === "edit.snapshot");
          try {
            emit({ t: "edit.state", base: 1, updates: [seed], seed: false, seq: 0 });
            composing(true);
            update("Final");
            const own = socket.sent.filter((m) => m.t === "edit.update").at(-1)!;
            assert.ok(own, "local edit went through the real sender");
            Y.applyUpdate(remote, fromB64(own.u));
            const gap = scenario === "sequence gap";
            emit({ t: "edit.ack", seq: gap ? 2 : 1 });
            let expected = "Final";
            if (scenario === "held remote" || gap) {
              expected = "Final remote";
              applyLocalText(remote, expected);
              if (!gap) emit({ t: "edit.update", seq: 2, u: toB64(Y.encodeStateAsUpdate(remote)) });
            }
            const n = scenario === "held remote" || gap ? 3 : 2;
            emit({ t: "edit.compact", n });
            assert.equal(snapshots().length, 0, "never snapshot during composition");
            composing(false);
            assert.equal(snapshots().length, 0, "wait for the final input callback");
            if (scenario === "final input") { expected = "Committed"; update(expected); }
            if (scenario === "restart composition") {
              composing(true);
              flushDeferred();
              assert.equal(snapshots().length, 0, "a new composition still blocks the old callback");
              composing(false);
            }
            if (scenario === "close room") {
              await close();
              flushDeferred();
              assert.equal(snapshots().length, 0, "closed documents cannot answer old requests");
              return;
            }
            flushDeferred();
            if (gap) {
              assert.equal(snapshots().length, 0, "ending composition cannot bypass a missing sequence");
              emit({ t: "edit.update", seq: 1, u: toB64(Y.encodeStateAsUpdate(remote)) });
            }
            assert.equal(snapshots().length, 1, "compaction completes without another acknowledgment");
            assert.equal(snapshots()[0].n, n);
            const restored = new Y.Doc();
            try {
              Y.applyUpdate(restored, fromB64(snapshots()[0].u));
              assert.equal(restored.getText(TEXT_KEY).toString(), expected);
            } finally { restored.destroy(); }
            flushDeferred();
            assert.equal(snapshots().length, 1, "the pending request is consumed once");
          } finally {
            if (!closed) await close();
            remote.destroy();
            timers.clear();
          }
        });
      }
      for (const scenario of ["end after state", "callback crosses state", "new held after state"]) {
        await t.test(`${kind}: reconnect retires held sequence numbers (${scenario})`, async () => {
          const sid = `reconnect-${kind}`;
          const remote = openShared([], true, "Draft").doc;
          const seed = toB64(Y.encodeStateAsUpdate(remote));
          socket.sent = [];
          timers.clear();
          __editTest.reset();
          editStore().set({ open: true, shared: true, sid, base: 1, original: "Draft", text: "Draft" });
          const emit = (msg: Record<string, unknown>) => socket.emit({ sid, doc: kind, ...msg });
          const composing = (on: boolean) => setComposing(on);
          const text = () => editStore().get().text;
          const local = (value: string) => { editOp().setText(value); };
          const changeRemote = (value: string) => {
            const before = Y.encodeStateVector(remote);
            applyLocalText(remote, value);
            return toB64(Y.encodeStateAsUpdate(remote, before));
          };
          const acceptOwn = (seq: number) => {
            const own = socket.sent.filter((m) => m.t === "edit.update").at(-1)!;
            assert.ok(own, "use the real room sender's update");
            Y.applyUpdate(remote, fromB64(own.u));
            emit({ t: "edit.ack", seq });
          };
          const snapshots = () => socket.sent.filter((m) => m.t === "edit.snapshot");
          try {
            // A full-state update can occur repeatedly in the durable log after rejoins.
            emit({ t: "edit.state", base: 1, updates: Array(400).fill(seed), seed: false, seq: 0 });
            composing(true);
            local("Draft local"); // Local input not acknowledged before the connection drops.
            const oldHeld = changeRemote("Old Draft");
            emit({ t: "edit.update", seq: 400, u: oldHeld });
            assert.equal(text(), "Draft local", "hold the old relay during composition");
            emit({ t: "edit.compact", n: 401 });
            assert.equal(snapshots().length, 0);
            if (scenario === "callback crosses state") composing(false);

            // Another screen compacted through 401; reload numbers that one snapshot as 0.
            emit({ t: "closed" });
            emit({ t: "hello", sessions: [] });
            assert.equal(socket.sent.at(-1)!.t, "edit.join", "the room actually rejoins");
            emit({ t: "edit.state", base: 1, updates: [toB64(Y.encodeStateAsUpdate(remote))], seed: false, seq: 0 });
            assert.equal(text(), "Old Draft local", "rejoining preserves held content and local input");
            acceptOwn(1); // The reconnect catch-up contains the local input as well.
            const fresh = scenario === "new held after state";
            if (fresh) {
              emit({ t: "edit.update", seq: 2, u: changeRemote("Fresh Old Draft local") });
              assert.equal(text(), "Old Draft local", "new-log relays still wait for composition");
            }
            if (scenario !== "callback crosses state") composing(false);
            flushDeferred();
            const prefix = fresh ? "Fresh Old Draft local" : "Old Draft local";
            assert.equal(text(), prefix);
            assert.equal(snapshots().length, 0, "discard the old pending boundary on rejoin");

            for (let seq = fresh ? 3 : 2; seq <= 399; seq++) {
              local(`${prefix} ${seq}`);
              acceptOwn(seq);
            }
            // Current seq 400 is independent of the old held seq 400. Delay only its relay.
            const delayed = changeRemote(`New ${prefix} 399`);
            local(`${prefix} 401`);
            acceptOwn(401);
            emit({ t: "edit.compact", n: 402 });
            assert.equal(snapshots().length, 0, "an old held number cannot fill the new seq-400 gap");
            emit({ t: "edit.update", seq: 400, u: delayed });
            assert.equal(snapshots().length, 1, "compact when the actual new seq 400 is applied");
            assert.equal(snapshots()[0].n, 402);
            const restored = new Y.Doc();
            try {
              Y.applyUpdate(restored, fromB64(snapshots()[0].u));
              const restoredText = restored.getText(TEXT_KEY).toString();
              assert.equal(restoredText, `New ${prefix} 401`, "restoring keeps old, local and delayed new edits");
            } finally { restored.destroy(); }
            flushDeferred();
            assert.equal(snapshots().length, 1, "the boundary is consumed once");
          } finally {
            editOp().cancel();
            remote.destroy();
            timers.clear();
          }
        });
      }
      for (const scenario of ["end after hello", "callback before state", "held before state", "closed before hello", "hello without closed"]) {
        await t.test(`${kind}: invalidate old compaction before replacement state (${scenario})`, async () => {
          socket.sent = [];
          timers.clear();
          const room = await openRoom(kind, `old-boundary-${kind}`);
          try {
            room.state(Array(400).fill(room.seed));
            room.composing(true);
            room.local("Draft local");
            room.acceptOwn(400);
            const held = scenario === "held before state";
            if (held) room.emit({ t: "edit.update", seq: 401, u: room.changeRemote("Old Draft local") });
            room.emit({ t: "edit.compact", n: held ? 402 : 401 });
            assert.equal(room.snapshots().length, 0);
            if (scenario === "callback before state" || scenario === "closed before hello") room.composing(false);
            if (scenario !== "hello without closed") room.emit({ t: "closed" });
            if (scenario === "closed before hello") {
              flushDeferred();
              assert.equal(room.snapshots().length, 0, "closing invalidates a queued composition callback immediately");
            }
            room.emit({ t: "hello", sessions: [] });
            assert.equal(socket.sent.at(-1)!.t, "edit.join");
            room.composing(false);
            flushDeferred();
            assert.equal(room.snapshots().length, 0, "an old boundary cannot be sent on the new connection before state");
            const kept = held ? "Old Draft local" : "Draft local";
            assert.equal(room.text(), kept, "ending composition keeps old held bytes and local input");

            // The replacement log reuses the old boundary number but contains unseen edits.
            room.changeRemote(`Fresh ${kept}`);
            room.state(Array(400).fill(toB64(Y.encodeStateAsUpdate(room.remote))));
            room.acceptOwn(400);
            assert.equal(room.snapshots().length, 0, "the previous request is gone even after the prefix catches up");
            room.emit({ t: "edit.compact", n: 401 });
            assert.equal(room.snapshots().length, 1, "a current request can still compact");
            assert.equal(restoredText(kind, room.snapshots()[0]), `Fresh ${kept}`);
          } finally {
            await room.close();
            room.remote.destroy();
            timers.clear();
          }
        });
      }
      for (const scenario of ["initial join", "initial without composition", "empty initial join", "reconnect", "callback crosses state", "end before state", "ack and compact before state"]) {
        await t.test(`${kind}: replay current-join events after state (${scenario})`, async () => {
          socket.sent = [];
          timers.clear();
          const room = await openRoom(kind, `before-state-${kind}`);
          try {
            const reconnect = ["reconnect", "callback crosses state", "end before state", "ack and compact before state"].includes(scenario);
            const empty = scenario === "empty initial join";
            const composing = scenario !== "initial without composition";
            if (reconnect) {
              room.state(Array(400).fill(room.seed));
              room.composing(true);
              room.local("Draft local"); // Preserve local bytes that were not acknowledged on the old connection.
              room.emit({ t: "edit.update", seq: 400, u: room.changeRemote("Old Draft") });
              room.emit({ t: "edit.compact", n: 401 });
              if (scenario === "callback crosses state") room.composing(false);
              room.emit({ t: "closed" });
              room.emit({ t: "hello", sessions: [] });
            } else if (composing) room.composing(true);

            const captured = empty ? [] : Array(400).fill(toB64(Y.encodeStateAsUpdate(room.remote)));
            const currentSeq = empty ? 0 : 400;
            const relay = empty ? room.seed : room.changeRemote(reconnect ? "Fresh Old Draft" : "Fresh Draft");
            room.emit({ t: "edit.update", seq: currentSeq, u: relay });
            const earlyAck = scenario === "ack and compact before state";
            if (earlyAck) room.emit({ t: "edit.ack", seq: 401 });
            room.emit({ t: "edit.compact", n: currentSeq + 2 });
            assert.equal(room.snapshots().length, 0, "pre-state requests cannot use the previous prefix or document");
            if (scenario === "end before state") {
              room.composing(false);
              flushDeferred();
              assert.equal(room.snapshots().length, 0, "ending composition cannot answer even a fresh request before state");
              assert.equal(room.text(), "Old Draft local", "only old held bytes are applied while the new state is pending");
            }
            room.state(captured);
            assert.equal(room.snapshots().length, 0, "a missing current sequence or own ack still blocks the boundary");

            if (empty) {
              room.composing(false);
              flushDeferred();
              assert.equal(room.text(), "Draft", "the seed relay survives an empty captured state");
              room.local("Draft local");
            } else if (!reconnect) room.local(composing ? "Draft local" : "Fresh Draft local");
            room.acceptOwn(earlyAck ? 402 : currentSeq + 1);
            if (composing && scenario !== "callback crosses state" && scenario !== "end before state" && !empty) {
              assert.equal(room.snapshots().length, 0, "the current relay counts only after composition applies it");
              room.composing(false);
            }
            flushDeferred();
            const expected = empty ? "Draft local" : reconnect ? "Fresh Old Draft local" : "Fresh Draft local";
            assert.equal(room.text(), expected);
            assert.equal(room.snapshots().length, 1, "the preserved current sequence completes the prefix without reconnecting again");
            assert.equal(room.snapshots()[0].n, currentSeq + 2);
            assert.equal(restoredText(kind, room.snapshots()[0]), expected, "restore the actual sender's snapshot into a fresh document");

            room.local(`${expected} next`);
            room.acceptOwn(earlyAck ? 403 : currentSeq + 2);
            room.emit({ t: "edit.compact", n: earlyAck ? 404 : currentSeq + 3 });
            assert.equal(room.snapshots().length, 2, "a lone editor continues compacting on later own acknowledgments");
            assert.equal(restoredText(kind, room.snapshots()[1]), `${expected} next`);
          } finally {
            await room.close();
            room.remote.destroy();
            timers.clear();
          }
        });
      }
      await t.test(`${kind}: closing invalidates compaction before its asynchronous flush completes`, async () => {
        socket.sent = [];
        timers.clear();
        const room = await openRoom(kind, `closing-${kind}`);
        try {
          room.state();
          room.composing(true);
          room.local("Draft local");
          room.acceptOwn(1);
          room.emit({ t: "edit.compact", n: 2 });
          room.composing(false);
          const closing = room.close();
          flushDeferred();
          room.emit({ t: "edit.compact", n: 2 });
          assert.equal(room.snapshots().length, 0, "neither a queued callback nor a new request can compact a closing room");
          await closing;
        } finally {
          await room.close();
          room.remote.destroy();
          timers.clear();
        }
      });
      await t.test(`${kind}: switching rooms drops pre-state events and deferred callbacks`, async () => {
        socket.sent = [];
        timers.clear();
        const first = await openRoom(kind, `switch-from-${kind}`);
        let second: Awaited<ReturnType<typeof openRoom>> | null = null;
        try {
          first.state(Array(400).fill(first.seed));
          first.composing(true);
          first.emit({ t: "edit.update", seq: 400, u: first.changeRemote("Old Draft") });
          first.emit({ t: "edit.compact", n: 401 });
          first.composing(false);
          first.emit({ t: "closed" });
          first.emit({ t: "hello", sessions: [] });
          first.emit({ t: "edit.update", seq: 400, u: first.changeRemote("Queued Old Draft") });
          first.emit({ t: "edit.ack", seq: 401 });
          first.emit({ t: "edit.compact", n: 402 });
          second = await openRoom(kind, `switch-to-${kind}`);
          first.emit({ t: "edit.state", base: 1, updates: [first.seed], seq: 0 });
          second.state();
          flushDeferred();
          assert.equal(first.snapshots().length, 0, "the departed room cannot answer a pending request");
          assert.equal(second.text(), "Draft", "neither queued bytes nor deferred callbacks enter the new room");
          second.local("Draft next");
          second.acceptOwn(1);
          second.emit({ t: "edit.compact", n: 2 });
          assert.equal(second.snapshots().length, 1, "the new room has independent sequence accounting");
          assert.equal(restoredText(kind, second.snapshots()[0]), "Draft next");
        } finally {
          if (second) { await second.close(); second.remote.destroy(); }
          else await first.close();
          first.remote.destroy();
          timers.clear();
        }
      });
    }
  } finally {
    __editTest.reset();
    liveStore.set({ link: "connecting" });
    globals.forEach((key, index) => {
      const descriptor = descriptors[index];
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else Reflect.deleteProperty(globalThis, key);
    });
  }
});
