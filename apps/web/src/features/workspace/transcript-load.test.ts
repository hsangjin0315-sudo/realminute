import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { wsOp, wsStore } from "./workspace-store.ts";

const initial = structuredClone(wsStore().get());

function segmentPayload(who: string) {
  return {
    segments: [{ speaker: "spk_1", start_sec: 1.5, end_sec: 4.0, text: `${who} line` }],
  };
}

describe("transcript loader session binding", () => {
  beforeEach(() => {
    wsStore().set(structuredClone(initial));
  });
  afterEach(() => {
    mock.restoreAll();
    wsStore().set(structuredClone(initial));
  });

  it("loads every transcript page, including segments beyond the first 2000", async () => {
    const segments = Array.from({ length: 4001 }, (_, i) => ({
      speaker: "spk_1", start_sec: i, end_sec: i + 1, text: `Synthetic line ${i}`,
    }));
    const offsets: number[] = [];
    wsStore().set({ sid: "meeting-long" });
    mock.method(globalThis, "fetch", async (url: string) => {
      const u = new URL(url as string, "http://localhost");
      assert.equal(u.pathname.endsWith("/transcript/segments"), true);
      assert.equal(u.searchParams.get("session_id"), "meeting-long");
      const offset = Number(u.searchParams.get("offset") ?? 0);
      offsets.push(offset);
      const page = segments.slice(offset, offset + 2000);
      return Response.json({
        ok: true, segments: page, count: page.length, total: segments.length,
        next_offset: offset + page.length < segments.length ? offset + page.length : null,
      });
    });
    await wsOp().loadTranscript();
    assert.deepEqual(offsets, [0, 2000, 4000]);
    const t = wsStore().get().transcript;
    assert.equal(t.status, "ready");
    assert.deepEqual(t.segments, segments);
    assert.equal(t.segments[4000]?.text, "Synthetic line 4000");
  });

  it("says empty for a meeting with no lines and error when the request fails", async () => {
    wsStore().set({ sid: "meeting-empty" });
    mock.method(globalThis, "fetch", async () => Response.json({ ok: true, segments: [], next_offset: null }));
    await wsOp().loadTranscript();
    assert.equal(wsStore().get().transcript.status, "empty");
    mock.restoreAll();
    mock.method(globalThis, "fetch", async () => new Response(JSON.stringify({ ok: false, error: "boom" }), { status: 500 }));
    await wsOp().loadTranscript();
    assert.equal(wsStore().get().transcript.status, "error");
    assert.deepEqual(wsStore().get().transcript.segments, []);
  });

  it("treats a 404 as no transcript yet, not as a failure", async () => {
    wsStore().set({ sid: "meeting-untranscribed" });
    mock.method(globalThis, "fetch", async () => new Response(JSON.stringify({ ok: false, error: "none yet" }), { status: 404 }));
    await wsOp().loadTranscript();
    assert.equal(wsStore().get().transcript.status, "empty");
    assert.equal(wsStore().get().transcript.error, "");
  });

  it("does not follow a continuation that fails to advance", async () => {
    let requests = 0;
    wsStore().set({ sid: "meeting-loop" });
    mock.method(globalThis, "fetch", async () => {
      requests += 1;
      // A second request fails promptly even if the loader lacks its loop guard.
      if (requests > 1) throw new Error("Repeated continuation");
      return Response.json({ ...segmentPayload("Loop"), next_offset: 0 });
    });
    await wsOp().loadTranscript();
    assert.equal(requests, 1);
    assert.equal(wsStore().get().transcript.status, "error");
    assert.deepEqual(wsStore().get().transcript.segments, []);
  });

  for (const fails of [false, true]) {
    it(`a late continuation ${fails ? "failure" : "success"} for A leaves B's lines intact`, async () => {
      const ops = wsOp();
      const offsetsA: number[] = [];
      let releaseA!: () => void;
      const gateA = new Promise<void>((resolve) => { releaseA = resolve; });
      let continuationStarted!: () => void;
      const started = new Promise<void>((resolve) => { continuationStarted = resolve; });
      wsStore().set({ sid: "meeting-a" });
      mock.method(globalThis, "fetch", async (url: string) => {
        const u = new URL(url as string, "http://localhost");
        const sid = u.searchParams.get("session_id");
        if (sid === "meeting-a") {
          const offset = Number(u.searchParams.get("offset") ?? 0);
          offsetsA.push(offset);
          if (offset === 0) return Response.json({ ...segmentPayload("A first"), next_offset: 2000 });
          continuationStarted();
          await gateA;
          if (fails) throw new TypeError("connection lost");
          return Response.json({ ...segmentPayload("A late"), next_offset: 4000 });
        }
        return Response.json(segmentPayload("B"));
      });
      const pendingA = ops.loadTranscript();
      const entered = await Promise.race([started.then(() => true), pendingA.then(() => false)]);
      assert.equal(entered, true, "A must request its transcript continuation");
      wsStore().set({ sid: "meeting-b" });
      try {
        await ops.loadTranscript();
        assert.equal(wsStore().get().transcript.segments[0]?.text, "B line");
      } finally {
        releaseA();
        await pendingA;
      }
      assert.deepEqual(offsetsA, [0, 2000]);
      assert.equal(wsStore().get().transcript.status, "ready");
      assert.equal(wsStore().get().transcript.segments.length, 1);
      assert.equal(wsStore().get().transcript.segments[0]?.text, "B line");
    });
  }

  it("a late response for A does not overwrite B's lines", async () => {
    const ops = wsOp();
    wsStore().set({ sid: "meeting-a" });
    let releaseA!: () => void;
    const gateA = new Promise<void>((resolve) => { releaseA = resolve; });
    mock.method(globalThis, "fetch", async (url: string) => {
      const u = new URL(url as string, "http://localhost");
      if (u.searchParams.get("session_id") === "meeting-a") {
        await gateA;
        return Response.json(segmentPayload("A"));
      }
      return Response.json(segmentPayload("B"));
    });
    const pendingA = ops.loadTranscript();
    wsStore().set({ sid: "meeting-b" });
    await ops.loadTranscript();
    assert.equal(wsStore().get().transcript.segments[0]?.text, "B line");
    releaseA();
    await pendingA;
    assert.equal(wsStore().get().transcript.segments[0]?.text, "B line");
    assert.equal(wsStore().get().transcript.status, "ready");
  });

  it("a late failure for A does not turn B's lines into an error", async () => {
    const ops = wsOp();
    wsStore().set({ sid: "meeting-a" });
    let releaseA!: () => void;
    const gateA = new Promise<void>((resolve) => { releaseA = resolve; });
    mock.method(globalThis, "fetch", async (url: string) => {
      const u = new URL(url as string, "http://localhost");
      if (u.searchParams.get("session_id") === "meeting-a") {
        await gateA;
        throw new TypeError("connection lost");
      }
      return Response.json(segmentPayload("B"));
    });
    const pendingA = ops.loadTranscript();
    wsStore().set({ sid: "meeting-b" });
    await ops.loadTranscript();
    releaseA();
    await pendingA;
    assert.equal(wsStore().get().transcript.status, "ready");
    assert.equal(wsStore().get().transcript.segments[0]?.text, "B line");
  });
});
