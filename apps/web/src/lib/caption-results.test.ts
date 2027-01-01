import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { createCaptionResults, parseSnapshot } from "./caption-results.ts";

import type { SessionId } from "./caption-input.ts";

const tracked: AbortController[] = [];
function trackedController(): AbortSignal {
  const controller = new AbortController();
  tracked.push(controller);
  return controller.signal;
}
afterEach(() => {
  for (const controller of tracked.splice(0)) {
    try { controller.abort(); } catch {}
  }
});

const SID = "session-1";
const RUN = "abcdef0123456789abcdef0123456789";
const RATE = 48000;
const TEST_SID = SID as unknown as SessionId;

function runOf(generation: AbortSignal, over: Record<string, unknown> = {}) {
  return { sid: SID, run: RUN, sampleRate: RATE, generation, ...over } as unknown as Parameters<typeof parseSnapshot>[1];
}

function segment(id: number, kind: string, text: string, revision = 1) {
  return {
    id, revision, kind, text,
    first_seq: 0, last_seq: 0, start_sample: 0, end_sample: 240,
  };
}

function envelope(over: Record<string, unknown> = {}) {
  return {
    ok: true,
    snapshot: {
      session_id: SID, run: RUN, sample_rate: RATE, cursor: 1, reset: true,
      evicted_through: 0, state: { status: "active", input_gaps: 0 },
      finals: [], partial: null, ...over,
    },
  };
}

function withFetch(handler: (url: string, init: Record<string, unknown>) => Promise<Response>) {
  const previous = globalThis.fetch;
  globalThis.fetch = ((url: unknown, init: unknown) => handler(String(url), (init ?? {}) as Record<string, unknown>)) as typeof fetch;
  return () => { globalThis.fetch = previous; };
}

function jsonResponse(status: number, value: unknown, headers: Record<string, string> = {}) {
  return new Response(JSON.stringify(value), { status, headers: { "Content-Type": "application/json", ...headers } });
}

function stateOf(store: ReturnType<typeof createCaptionResults>) {
  return store.get();
}

test("parser accepts a valid window and rejects malformed shapes", () => {
  const generation = trackedController();
  const expected = runOf(generation);
  const good = envelope({ finals: [segment(1, "final", "가")], partial: segment(2, "partial", "나") });
  const accepted = parseSnapshot(good, expected);
  assert.equal(accepted.kind, "accepted");
  for (const bad of [
    { ok: false },
    envelope({ session_id: "other" }),
    envelope({ run: "0".repeat(32) }),
    envelope({ sample_rate: 44100 }),
    envelope({ run: "ABCDEF0123456789ABCDEF0123456789" }),
    envelope({ cursor: -1 }),
    envelope({ cursor: 2 ** 53 }),
    envelope({ reset: "yes" }),
    envelope({ evicted_through: 2 }),
    envelope({ state: { status: "failed", reason: "nope", input_gaps: 0 } }),
    envelope({ finals: [segment(1, "final", "가"), segment(1, "final", "나")] }),
    envelope({ finals: [segment(2, "final", "가"), segment(1, "final", "나")] }),
    envelope({ finals: [segment(1, "final", "   ")] }),
    envelope({ finals: [segment(1, "final", "a\u0001b")] }),
    envelope({ finals: [segment(1, "partial", "가")] }),
    envelope({ partial: segment(1, "partial", "가"), finals: [segment(1, "final", "가")] }),
    envelope({ finals: [segment(1, "final", "가", 0)] }),
    envelope({ finals: [{ ...segment(1, "final", "가"), first_seq: 5, last_seq: 2 }] }),
    envelope({ finals: [{ ...segment(1, "final", "가"), start_sample: 9, end_sample: 9 }] }),
  ]) {
    assert.equal(parseSnapshot(bad, expected).kind, "invalid");
  }
});

test("parser counts codepoints rather than utf16 units", () => {
  const generation = trackedController();
  const expected = runOf(generation);
  const wide = "가".repeat(2048);
  assert.equal(parseSnapshot(envelope({ finals: [segment(1, "final", wide)] }), expected).kind, "accepted");
  assert.equal(parseSnapshot(envelope({ finals: [segment(1, "final", `${wide}가`)] }), expected).kind, "invalid");
  const astral = "😀".repeat(2048);
  assert.equal(astral.length, 4096);
  assert.equal(parseSnapshot(envelope({ finals: [segment(1, "final", astral)] }), expected).kind, "accepted");
  assert.equal(parseSnapshot(envelope({ finals: [segment(1, "final", `${astral}가`)] }), expected).kind, "invalid");
});

test("store replaces the whole window and flags resync", async () => {
  const terminals: unknown[] = [];
  const store = createCaptionResults({ onTerminal: (value) => { terminals.push(value); } });
  const generation = trackedController();
  const restore = withFetch(async () => jsonResponse(200, envelope({
    cursor: 2, reset: true, evicted_through: 0,
    finals: [segment(1, "final", "가")], partial: segment(2, "partial", "나"),
  })));
  try {
    store.accept({ kind: "running", value: runOf(generation) });
    assert.equal(stateOf(store).kind, "waiting");
    await new Promise((resolve) => setTimeout(resolve, 50));
    const live = stateOf(store);
    assert.equal(live.kind, "live");
    if (live.kind === "live") {
      assert.equal(live.finals.length, 1);
      assert.equal(live.partial?.text, "나");
      assert.equal(live.resynced, true);
    }
    assert.deepEqual(terminals, []);
  } finally {
    restore();
  }
});

test("an unsupported language ends the caption lease with a reason the panel can display", { timeout: 3000 }, async () => {
  const generation = trackedController();
  const restore = withFetch(async () => jsonResponse(200, envelope({
    state: { status: "failed", reason: "unsupported-language", input_gaps: 0 },
  })));
  try {
    const store = await new Promise<ReturnType<typeof createCaptionResults>>((resolve) => {
      const results = createCaptionResults({ onTerminal: () => resolve(results) });
      results.accept({ kind: "running", value: runOf(generation) });
    });
    assert.deepEqual(store.get(), { kind: "failed", sid: SID, reason: "unsupported-language" });
  } finally {
    restore();
  }
});

test("store rejects cursor regression and stale eviction as protocol failures", async () => {
  const seen: Array<{ generation: AbortSignal; reason: string }> = [];
  const store = createCaptionResults({ onTerminal: (value) => { seen.push(value as { generation: AbortSignal; reason: string }); } });
  const firstSignal = trackedController();
  const first = { signal: firstSignal };
  let calls = 0;
  const restore = withFetch(async () => {
    calls += 1;
    if (calls === 1) return jsonResponse(200, envelope({ cursor: 5, reset: true }));
    return jsonResponse(200, envelope({ cursor: 3, reset: false, evicted_through: 0 }));
  });
  try {
    store.accept({ kind: "running", value: runOf(first.signal) });
    const deadline = Date.now() + 5000;
    while (stateOf(store).kind !== "failed" && Date.now() < deadline) {
      await new Promise((resolve) => setTimeout(resolve, 50));
    }
    const view = stateOf(store);
    assert.equal(view.kind, "failed");
    assert.equal(seen.length, 1);
    assert.equal(seen[0].reason, "protocol");
    assert.equal(seen[0].generation, first.signal);
  } finally {
    restore();
  }
  const second = { signal: trackedController() };
  const store2 = createCaptionResults({ onTerminal: () => {} });
  const restore2 = withFetch(async () => jsonResponse(200, envelope({ cursor: 4, reset: false, evicted_through: 6 })));
  try {
    store2.accept({ kind: "running", value: runOf(second.signal) });
    const deadline = Date.now() + 5000;
    while (stateOf(store2).kind !== "failed" && Date.now() < deadline) {
      await new Promise((resolve) => setTimeout(resolve, 50));
    }
    assert.equal(stateOf(store2).kind, "failed");
  } finally {
    restore2();
  }
});

test("store rejects cursor regression even when the server marks reset", async () => {
  const seen: Array<{ generation: AbortSignal; reason: string }> = [];
  const store = createCaptionResults({ onTerminal: (value) => { seen.push(value as { generation: AbortSignal; reason: string }); } });
  const signal = trackedController();
  let calls = 0;
  const restore = withFetch(async () => {
    calls += 1;
    if (calls === 1) return jsonResponse(200, envelope({ cursor: 5, reset: true }));
    return jsonResponse(200, envelope({ cursor: 3, reset: true, evicted_through: 0 }));
  });
  try {
    store.accept({ kind: "running", value: runOf(signal) });
    const deadline = Date.now() + 5000;
    while (stateOf(store).kind !== "failed" && Date.now() < deadline) {
      await new Promise((resolve) => setTimeout(resolve, 50));
    }
    assert.equal(stateOf(store).kind, "failed");
    assert.equal(seen.length, 1);
    assert.equal(seen[0].reason, "protocol");
    assert.equal(seen[0].generation, signal);
  } finally {
    restore();
  }
});

test("an oversized body cancels the owned reader", async () => {
  let cancelled = 0;
  const store = createCaptionResults({ onTerminal: () => {} });
  const generation = trackedController();
  const restore = withFetch(async () => new Response(new ReadableStream({
    start(controller) { controller.enqueue(new Uint8Array(65537)); },
    cancel() { cancelled += 1; },
  })));
  try {
    store.accept({ kind: "running", value: runOf(generation) });
    const deadline = Date.now() + 5000;
    while (stateOf(store).kind !== "failed" && Date.now() < deadline) {
      await new Promise((resolve) => setTimeout(resolve, 50));
    }
    assert.equal(stateOf(store).kind, "failed");
    assert.equal(cancelled, 1);
  } finally {
    restore();
  }
});

test("a non-retryable 4xx ends the lease instead of retrying", async () => {
  const seen: Array<{ generation: AbortSignal; reason: string }> = [];
  const store = createCaptionResults({ onTerminal: (value) => { seen.push(value as { generation: AbortSignal; reason: string }); } });
  const generation = trackedController();
  let calls = 0;
  const restore = withFetch(async () => {
    calls += 1;
    return jsonResponse(422, { ok: false });
  });
  try {
    store.accept({ kind: "running", value: runOf(generation) });
    const deadline = Date.now() + 5000;
    while (stateOf(store).kind !== "failed" && Date.now() < deadline) {
      await new Promise((resolve) => setTimeout(resolve, 50));
    }
    assert.equal(stateOf(store).kind, "failed");
    assert.equal(seen.length, 1);
    assert.equal(seen[0].reason, "protocol");
    await new Promise((resolve) => setTimeout(resolve, 400));
    assert.equal(calls, 1);
    assert.equal(stateOf(store).kind, "failed");
  } finally {
    restore();
  }
});

test("store retries transient faults and gives up after three retries", async () => {
  const store = createCaptionResults({ onTerminal: () => {} });
  const generation = trackedController();
  let calls = 0;
  const restore = withFetch(async () => {
    calls += 1;
    if (calls <= 3) return jsonResponse(429, { ok: false }, { "retry-after": "1" });
    return jsonResponse(200, envelope({ cursor: 1, reset: true, partial: segment(1, "partial", "다") }));
  });
  try {
    store.accept({ kind: "running", value: runOf(generation) });
    await new Promise((resolve) => setTimeout(resolve, 300));
    assert.equal(stateOf(store).kind, "retrying");
    const deadline = Date.now() + 8000;
    while (stateOf(store).kind !== "live" && Date.now() < deadline) {
      await new Promise((resolve) => setTimeout(resolve, 50));
    }
    assert.equal(stateOf(store).kind, "live");
    assert.equal(calls, 4);
  } finally {
    restore();
  }
  const store2 = createCaptionResults({ onTerminal: () => {} });
  const generation2 = trackedController();
  const restore2 = withFetch(async () => jsonResponse(500, { ok: false }));
  try {
    store2.accept({ kind: "running", value: runOf(generation2) });
    await new Promise((resolve) => setTimeout(resolve, 9000));
    assert.equal(stateOf(store2).kind, "failed");
  } finally {
    restore2();
  }
});

test("pause keeps only the shown final captions for the same meeting", { timeout: 2000 }, async () => {
  const store = createCaptionResults({ onTerminal: () => {} });
  const controller = new AbortController();
  const restore = withFetch(async () => jsonResponse(200, envelope({
    cursor: 2,
    finals: [segment(1, "final", "확정 문장")],
    partial: segment(2, "partial", "작성 중"),
  })));
  try {
    const ready = new Promise<void>((resolve) => {
      const unsubscribe = store.subscribe(() => {
        if (store.get().kind !== "live") return;
        unsubscribe();
        resolve();
      });
    });
    store.accept({ kind: "running", value: runOf(controller.signal) });
    await ready;
    controller.abort();
    const pause = { kind: "empty", generation: controller.signal, sid: TEST_SID, reason: "paused" } as const;
    store.accept(pause);
    store.accept(pause);
    assert.deepEqual(store.get(), {
      kind: "paused", sid: TEST_SID, finals: [{ id: 1, revision: 1, text: "확정 문장" }],
    });
    store.accept({ ...pause, reason: "closed" });
    assert.deepEqual(store.get(), { kind: "hidden" });
  } finally {
    controller.abort();
    restore();
  }
});

test("late responses never contaminate a newer run", async () => {
  const store = createCaptionResults({ onTerminal: () => {} });
  const old = new AbortController();
  tracked.push(old);
  let release!: (value: Response) => void;
  const gate = new Promise<Response>((resolve) => { release = resolve; });
  const restore = withFetch(async () => gate);
  try {
    store.accept({ kind: "running", value: runOf(old.signal) });
    await new Promise((resolve) => setTimeout(resolve, 30));
    old.abort();
    store.accept({ kind: "empty", generation: old.signal, sid: TEST_SID, reason: "paused" });
    assert.equal(stateOf(store).kind, "paused");
    release(jsonResponse(200, envelope({ partial: segment(1, "partial", "옛문장") })));
    await new Promise((resolve) => setTimeout(resolve, 80));
    assert.equal(stateOf(store).kind, "paused");
  } finally {
    restore();
  }
});

test("old empty events never clear a newer run", () => {
  const store = createCaptionResults({ onTerminal: () => {} });
  const old = trackedController();
  const fresh = trackedController();
  store.accept({ kind: "running", value: runOf(old) });
  store.accept({ kind: "empty", generation: fresh, sid: TEST_SID, reason: "paused" });
  assert.equal(stateOf(store).kind, "waiting");
  store.accept({ kind: "running", value: runOf(fresh) });
  store.accept({ kind: "empty", generation: old, sid: TEST_SID, reason: "paused" });
  assert.equal(stateOf(store).kind, "waiting");
  store.accept({ kind: "empty", generation: fresh, sid: TEST_SID, reason: "paused" });
  assert.equal(stateOf(store).kind, "paused");
});

test("subscriber faults stay inside the caption store", () => {
  const store = createCaptionResults({ onTerminal: () => {} });
  const seen: string[] = [];
  store.subscribe(() => { throw new Error("synthetic subscriber fault"); });
  store.subscribe(() => { seen.push(stateOf(store).kind); });
  const generation = trackedController();
  store.accept({ kind: "running", value: runOf(generation) });
  assert.deepEqual(seen, ["waiting"]);
  store.accept({ kind: "empty", generation, sid: TEST_SID, reason: "paused" });
  assert.deepEqual(seen, ["waiting", "paused"]);
});

test("forbidden and disabled responses end the lease without raw text", async () => {
  const store = createCaptionResults({ onTerminal: () => {} });
  const generation = trackedController();
  const restore = withFetch(async () => jsonResponse(403, { ok: false, block: "caption-forbidden" }));
  try {
    store.accept({ kind: "running", value: runOf(generation) });
    await new Promise((resolve) => setTimeout(resolve, 80));
    const view = stateOf(store);
    assert.equal(view.kind, "failed");
    if (view.kind === "failed") assert.equal(view.reason, "forbidden");
  } finally {
    restore();
  }
  const store2 = createCaptionResults({ onTerminal: () => {} });
  const generation2 = trackedController();
  const restore2 = withFetch(async () => jsonResponse(503, { ok: false, block: "caption-disabled" }));
  try {
    store2.accept({ kind: "running", value: runOf(generation2) });
    await new Promise((resolve) => setTimeout(resolve, 80));
    assert.equal(stateOf(store2).kind, "hidden");
  } finally {
    restore2();
  }
});

test("a blocked audio start asks for a tap and a later run replaces it", () => {
  const store = createCaptionResults({ onTerminal: () => {} });
  const generation = trackedController();
  store.accept({ kind: "empty", generation, sid: TEST_SID, reason: "gesture" });
  assert.deepEqual(stateOf(store), { kind: "tap", sid: TEST_SID });
  store.accept({ kind: "running", value: runOf(generation) });
  assert.equal(stateOf(store).kind, "waiting");
});
