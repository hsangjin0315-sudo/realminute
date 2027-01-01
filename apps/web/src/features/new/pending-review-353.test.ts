// #353 review: per-recording pending counts, rejected chunks stay pending,
// amount shown with warnings and after stop, donut gate for file uploads.
import { afterEach, beforeEach, describe, it, mock } from "node:test";
import { setImmediate as nextTurn } from "node:timers/promises";
import assert from "node:assert/strict";
import {
  pendingAfterStopText,
  pendingAudioProgress,
  pendingAudioText,
  pendingStore,
  recordingStepProgress,
} from "./pending-audio.ts";
import { statusBarModel } from "./note-view.ts";
import { answerConfirms } from "../../lib/confirm-fake.ts";
import { closeUnansweredConfirm } from "../../lib/notice-fakes.ts";
import { outbox, type OutChunk, type OutJob } from "../../lib/outbox.ts";
import { reg } from "../../registry.ts";
import { noteStore } from "../note/note-store.ts";
import { flowStore } from "./flow-store.ts";

const initialFlow = structuredClone(flowStore.get());
const initialNote = structuredClone(noteStore.get());
const originalReg = { ...reg };
const globals = ["window", "navigator", "localStorage", "MediaRecorder"] as const;
const descriptors = globals.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));

class FakeMedia {
  ondataavailable: ((evt: { data: Blob }) => void) | null = null;
  onstop: (() => void) | null = null;
  state = "recording";
  start() {}
  stop() { this.state = "inactive"; this.onstop?.(); }
  emit(text: string) { this.ondataavailable?.({ data: new Blob([text]) }); }
}
const ref: { rec: FakeMedia | null } = { rec: null };
const wait = (ms = 20) => new Promise((r) => setTimeout(r, ms));

describe("pending amount display after review (#353)", () => {
  it("shows the amount alongside connection warnings", () => {
    const base = { isRecording: true, stateText: "녹음 중", micText: "", recNotice: "" };
    const held = statusBarModel({
      ...base,
      stateText: "녹음 중 · 연결이 끊겨 이 기기에 모아 두고 있습니다. 연결되면 자동으로 보냅니다.",
      pendingSec: 180,
    });
    assert.equal(held.save.tone, "warn");
    assert.match(held.save.text, /연결이 끊겨/);
    assert.match(held.save.text, /이 기기에 남은 녹음 .* · 보내는 중/);
    const login = statusBarModel({
      ...base,
      stateText: "녹음 중 · 로그인이 풀렸습니다. 다시 로그인하면 이어서 보냅니다.",
      pendingSec: 180,
    });
    assert.equal(login.save.tone, "warn");
    assert.match(login.save.text, /로그인/);
    assert.match(login.save.text, /이 기기에 남은 녹음 .* · 보내는 중/);
    // Zero still says everything was sent, even next to a warning.
    const heldZero = statusBarModel({
      ...base,
      stateText: "녹음 중 · 연결이 끊겨 이 기기에 모아 두고 있습니다. 연결되면 자동으로 보냅니다.",
      pendingSec: 0,
    });
    assert.match(heldZero.save.text, /모두 보냄/);
    // Unknown counts keep the old generic wording.
    const unknown = statusBarModel({
      ...base,
      stateText: "녹음 중 · 연결이 끊겨 이 기기에 모아 두고 있습니다. 연결되면 자동으로 보냅니다.",
    });
    assert.equal(unknown.save.text, "연결이 끊겨 녹음을 이 기기에 모아 두고 있습니다");
  });

  it("renders the remaining amount after stop, including the all-sent transition", () => {
    const stopped = { isRecording: false as const, audioSource: "recording" as const, owner: "sess-1", producedSec: 4, pendingSec: 3 };
    assert.match(pendingAfterStopText(stopped) ?? "", /이 기기에 남은 녹음 .* · 보내는 중/);
    assert.equal(pendingAfterStopText({ ...stopped, pendingSec: 0 }), "보낼 음성 없음 · 모두 보냄");
    // Recording screen, file uploads, unknown or empty counts stay with the old wording.
    assert.equal(pendingAfterStopText({ ...stopped, isRecording: true }), null);
    assert.equal(pendingAfterStopText({ ...stopped, audioSource: "upload" }), null);
    assert.equal(pendingAfterStopText({ ...stopped, owner: null }), null);
    assert.equal(pendingAfterStopText({ ...stopped, pendingSec: null }), null);
    assert.equal(pendingAfterStopText({ ...stopped, producedSec: 0 }), null);
  });

  it("feeds the donut only for its owning recording, never for file uploads", () => {
    assert.deepEqual(recordingStepProgress("recording", 0, 10, 4), { done: 6, total: 10 });
    // A finished recording leaves produced>0/pending=0 behind: a later file upload
    // must fall back to its own ring ratio instead of a stale 100%.
    assert.equal(recordingStepProgress("upload", 0, 10, 0), null);
    assert.equal(recordingStepProgress("upload", 0, 10, 4), null);
    assert.equal(recordingStepProgress("recording", 1, 10, 4), null);
    assert.equal(recordingStepProgress(null, 0, 10, 4), null);
    assert.deepEqual(pendingAudioProgress(10, 0), { done: 10, total: 10 });
    assert.equal(pendingAudioText(0), "보낼 음성 없음 · 모두 보냄");
  });
});

describe("recorder pending across recordings (#353 review)", () => {
  beforeEach(async () => {
    flowStore.set(structuredClone(initialFlow));
    noteStore.set(structuredClone(initialNote));
    Object.assign(reg, originalReg);
    const { attachStore, __resetPendingForTest } = await import("./flow.ts");
    __resetPendingForTest();
    attachStore.set({ items: [] });
    ref.rec = null;
    const storage = new Map<string, string>();
    Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
      getItem: (key: string) => storage.get(key) ?? null,
      setItem: (key: string, value: string) => storage.set(key, value),
      removeItem: (key: string) => storage.delete(key),
    } });
    Object.defineProperty(globalThis, "window", { configurable: true, value: {
      setTimeout: (fn: () => void) => setTimeout(fn, 0), clearTimeout,
      setInterval: () => 0, clearInterval,
      addEventListener: () => {}, removeEventListener: () => {},
    } });
    Object.defineProperty(globalThis, "navigator", { configurable: true, value: {
      onLine: true, mediaDevices: { getUserMedia: async () => ({ getTracks: () => [] }) },
    } });
    const MediaMock = class {
      ondataavailable: ((evt: { data: Blob }) => void) | null = null;
      onstop: (() => void) | null = null;
      state = "recording";
      constructor() { ref.rec = this as unknown as FakeMedia; }
      start() {}
      stop() { this.state = "inactive"; this.onstop?.(); }
      emit(text: string) { this.ondataavailable?.({ data: new Blob([text]) }); }
    };
    Object.defineProperty(globalThis, "MediaRecorder", { configurable: true, value: MediaMock });
    reg.past = { ...reg.past, refreshSessions: async () => {}, openDetail: mock.fn(async () => {}) };
  });
  afterEach(async () => {
    mock.restoreAll();
    Object.assign(reg, originalReg);
    globals.forEach((key, index) => {
      const descriptor = descriptors[index];
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else Reflect.deleteProperty(globalThis, key);
    });
  });

  it("keeps the new recording's count when the old recording answers late", async () => {
    const { startRecording, stopRecording } = await import("./flow.ts");
    mock.method(outbox, "putChunk", async () => undefined);
    mock.method(outbox, "chunks", async () => []);
    mock.method(outbox, "chunkInventory", async () => []);
    mock.method(outbox, "putJob", async () => undefined);
    mock.method(outbox, "delJob", async () => undefined);
    mock.method(outbox, "delChunks", async () => undefined);
    let starts = 0;
    let resolveA: ((v: Response) => void) | null = null;
    let resolveB: ((v: Response) => void) | null = null;
    const chunkSids: string[] = [];
    let stops = 0;
    mock.method(globalThis, "fetch", async (url: string) => {
      const u = new URL(url, "http://localhost");
      if (u.pathname.endsWith("/chunk")) {
        const sid = u.searchParams.get("session_id") ?? "";
        chunkSids.push(`${sid}:${u.searchParams.get("seq")}`);
        if (sid.endsWith("-0")) return new Promise<Response>((r) => { resolveA = r; });
        return new Promise<Response>((r) => { resolveB = r; });
      }
      if (u.pathname.endsWith("/start")) {
        const sid = `sess-${starts++}`;
        return Response.json({ ok: true, session_id: sid });
      }
      if (u.pathname.endsWith("/stop")) {
        stops += 1;
        return Response.json({ ok: true });
      }
      if (u.pathname.endsWith("/transcribe")) return Response.json({ ok: true, done: true });
      return Response.json({ ok: true });
    });
    await startRecording();
    const sidA = flowStore.get().recordingSid;
    (ref.rec as unknown as FakeMedia).emit("a0");
    for (let i = 0; i < 100 && chunkSids.length < 1; i++) await wait();
    assert.equal(chunkSids.length, 1);
    // Stop A with its only request still pending, then start B and produce one chunk there.
    const stopA = stopRecording();
    await startRecording();
    const sidB = flowStore.get().recordingSid;
    assert.ok(sidA && sidB && sidA !== sidB);
    (ref.rec as unknown as FakeMedia).emit("b0");
    for (let i = 0; i < 100 && chunkSids.length < 2; i++) await wait();
    assert.equal(chunkSids.length, 2);
    assert.equal(pendingStore.get().owner, sidB);
    assert.equal(pendingStore.get().producedSec, 1);
    assert.equal(pendingStore.get().pendingSec, 1);
    // A's late answer settles only A's chunk: B still waits for its own ack.
    resolveA!(Response.json({ ok: true }));
    for (let i = 0; i < 100 && stops < 1; i++) await wait();
    assert.ok(stops >= 1, "A finished after its late answer");
    assert.equal(pendingStore.get().owner, sidB);
    assert.equal(pendingStore.get().producedSec, 1);
    assert.equal(pendingStore.get().pendingSec, 1);
    resolveB!(Response.json({ ok: true }));
    for (let i = 0; i < 100 && pendingStore.get().pendingSec !== 0; i++) await wait();
    assert.equal(pendingStore.get().pendingSec, 0);
    await stopA;
    await stopRecording();
  });

  it("keeps rejected fallback chunks pending without double counting", async () => {
    const { startRecording, stopRecording } = await import("./flow.ts");
    const { forgetIntake } = await import("../../lib/intake.ts");
    localStorage.setItem("realminute-intake", JSON.stringify({
      url: "https://intake.example", key: "test-key", expiresAt: 4102444800, record: true,
    }));
    const singles: number[] = [];
    let bundles = 0;
    let sealed = false;
    mock.method(outbox, "putChunk", async () => undefined);
    mock.method(outbox, "putJob", async () => undefined);
    mock.method(outbox, "delJob", async () => undefined);
    mock.method(outbox, "delChunks", async () => undefined);
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const u = new URL(url, "http://localhost");
      if (u.hostname === "intake.example") {
        const path = u.pathname.replace("/intake/v1/items/", "");
        if (init?.method === "PUT" && path.endsWith("/parts")) {
          bundles += 1;
          return Response.json({ ok: false, block: "batch-too-large", error: "Demo bundle too large" }, { status: 413 });
        }
        const single = path.match(/\/parts\/(\d+)$/);
        if (init?.method === "PUT" && single) {
          const seq = Number(single[1]);
          singles.push(seq);
          // One chunk is refused: it stays on this device and must stay pending.
          if (seq === 1) {
            return Response.json({ ok: false, block: "chunk-conflict", error: "Demo conflict" }, { status: 409 });
          }
          return Response.json({ ok: true, seq });
        }
        if (init?.method === "POST" && path.endsWith("/seal")) { sealed = true; return Response.json({ ok: true }); }
        if (!init?.method || init.method === "GET") {
          return Response.json(sealed ? { ok: true, done: true, session_id: "cloud-pending" } : { ok: true, parts: [] });
        }
        return Response.json({ ok: true });
      }
      return Response.json({ ok: true });
    });
    try {
      await startRecording();
      for (let i = 0; i < 10; i++) (ref.rec as unknown as FakeMedia).emit(`c${i}`);
      for (let i = 0; i < 200 && singles.length !== 10; i++) await wait(20);
      assert.ok(bundles >= 1, "the bundle was tried");
      assert.deepEqual([...singles].sort((a, b) => a - b), [0, 1, 2, 3, 4, 5, 6, 7, 8, 9]);
      // Nine accepted, one refused: the refused chunk is still only on this device.
      assert.equal(pendingStore.get().producedSec, 10);
      assert.equal(pendingStore.get().pendingSec, 1);
      const m = statusBarModel({ ...flowStore.get(), pendingSec: pendingStore.get().pendingSec });
      assert.match(m.save.text, /이 기기에 남은 녹음 .* · 보내는 중/);
      await stopRecording();
      assert.equal(sealed, false, "a refused chunk still blocks completion");
      assert.equal(pendingStore.get().pendingSec, 1);
    } finally {
      forgetIntake();
    }
  });

  it("shows the remaining amount after stop until every ack lands", async () => {
    const { startRecording, stopRecording } = await import("./flow.ts");
    const chunks = new Map<number, OutChunk>();
    mock.method(outbox, "putChunk", async (c: OutChunk) => { chunks.set(c.seq, c); return undefined; });
    mock.method(outbox, "chunks", async () => [...chunks.values()]);
    mock.method(outbox, "chunkInventory", async () => [...chunks.values()]);
    mock.method(outbox, "putJob", async () => undefined);
    mock.method(outbox, "delJob", async () => undefined);
    mock.method(outbox, "delChunks", async () => undefined);
    const resolvers: ((v: Response) => void)[] = [];
    mock.method(globalThis, "fetch", async (url: string) => {
      const u = new URL(url, "http://localhost");
      if (u.pathname.endsWith("/chunk")) return new Promise<Response>((r) => { resolvers.push(r); });
      if (u.pathname.endsWith("/start")) return Response.json({ ok: true, session_id: "after-stop-demo" });
      if (u.pathname.endsWith("/stop")) return Response.json({ ok: true });
      if (u.pathname.endsWith("/transcribe")) return Response.json({ ok: true, done: true });
      return Response.json({ ok: true });
    });
    await startRecording();
    (ref.rec as unknown as FakeMedia).emit("c0");
    (ref.rec as unknown as FakeMedia).emit("c1");
    for (let i = 0; i < 100 && resolvers.length !== 2; i++) await wait();
    assert.equal(resolvers.length, 2);
    const stopP = stopRecording();
    for (let i = 0; i < 100 && (flowStore.get().isRecording || pendingStore.get().pendingSec !== 2); i++) await wait();
    assert.equal(flowStore.get().isRecording, false);
    const owner = pendingStore.get().owner;
    assert.equal(pendingStore.get().producedSec, 2);
    assert.equal(pendingStore.get().pendingSec, 2);
    const during = pendingAfterStopText({
      isRecording: flowStore.get().isRecording,
      audioSource: flowStore.get().audioSource,
      owner,
      producedSec: pendingStore.get().producedSec,
      pendingSec: pendingStore.get().pendingSec,
    });
    assert.match(during ?? "", /이 기기에 남은 녹음 .* · 보내는 중/);
    for (const r of resolvers.splice(0)) r(Response.json({ ok: true }));
    for (let i = 0; i < 100 && pendingStore.get().pendingSec !== 0; i++) await wait();
    const after = pendingAfterStopText({
      isRecording: flowStore.get().isRecording,
      audioSource: flowStore.get().audioSource,
      owner: pendingStore.get().owner,
      producedSec: pendingStore.get().producedSec,
      pendingSec: pendingStore.get().pendingSec,
    });
    assert.equal(after, "보낼 음성 없음 · 모두 보냄");
    await stopP;
  });

  describe("pending amounts after explicit local-audio deletion", () => {
    let jobs: Map<string, OutJob>;
    let chunks: Map<string, OutChunk>;
    let confirmAnswer: boolean;
    let confirmations: string[];
    let stopAnswering: () => void;
    let chunkReply: (sid: string, seq: number) => Promise<Response>;

    const ok = () => Response.json({ ok: true });
    const gone = () => Response.json({ ok: false, error: "녹음 세션을 찾을 수 없습니다." }, { status: 404 });
    const amount = () => pendingAfterStopText({ ...flowStore.get(), ...pendingStore.get() });
    function signal() {
      let resolve!: () => void;
      const promise = new Promise<void>((done) => { resolve = done; });
      return { promise, resolve };
    }
    async function recordTwo() {
      const { startRecording } = await import("./flow.ts");
      await startRecording();
      const sid = flowStore.get().recordingSid;
      assert.ok(sid);
      assert.equal(flowStore.get().isRecording, true);
      (ref.rec as unknown as FakeMedia).emit("synthetic chunk 0");
      (ref.rec as unknown as FakeMedia).emit("synthetic chunk 1");
      return sid;
    }
    function assertDeleted() {
      assert.equal(jobs.size, 0);
      assert.equal(chunks.size, 0);
      assert.deepEqual(pendingStore.get(), { owner: null, producedSec: null, pendingSec: null });
      assert.equal(amount(), null, "deleted audio is neither sending nor reported as acknowledged");
    }

    beforeEach(() => {
      jobs = new Map();
      chunks = new Map();
      confirmAnswer = false;
      confirmations = [];
      let starts = 0;
      chunkReply = async (_sid, seq) => seq === 1 ? gone() : ok();
      stopAnswering = answerConfirms((ask) => {
        confirmations.push(ask.description);
        return confirmAnswer;
      });
      Object.defineProperty(window, "setTimeout", { configurable: true, value: (fn: () => void, ms: number) =>
        ms >= 5000 ? 0 : setTimeout(fn, 0),
      });
      mock.method(outbox, "putChunk", async (c: OutChunk) => {
        chunks.set(`${c.sid}:${c.seq}`, c);
        return undefined;
      });
      mock.method(outbox, "chunks", async (sid: string) => [...chunks.values()].filter((c) => c.sid === sid));
      mock.method(outbox, "chunkInventory", async (sid: string) => [...chunks.values()].filter((c) => c.sid === sid));
      mock.method(outbox, "delChunks", async (sid: string) => {
        for (const [key, c] of chunks) if (c.sid === sid) chunks.delete(key);
        return undefined;
      });
      mock.method(outbox, "putJob", async (j: OutJob) => { jobs.set(j.key, structuredClone(j)); return undefined; });
      mock.method(outbox, "delJob", async (key: string) => { jobs.delete(key); return undefined; });
      mock.method(outbox, "jobs", async () => [...jobs.values()]);
      mock.method(globalThis, "fetch", async (url: string) => {
        const u = new URL(url, "http://localhost");
        if (u.pathname.endsWith("/start")) return Response.json({ ok: true, session_id: `demo-pending-delete-${++starts}` });
        if (u.pathname.endsWith("/chunk")) return chunkReply(u.searchParams.get("session_id") ?? "", Number(u.searchParams.get("seq")));
        if (u.pathname.endsWith("/transcribe")) return Response.json({ ok: true, done: true });
        return ok();
      });
    });

    afterEach(() => {
      stopAnswering();
      closeUnansweredConfirm();
    });

    it("clears the remaining amount when the initial deletion confirmation is accepted", async () => {
      const { stopRecording, recoverLast, GONE_CONFIRM_TEXT } = await import("./flow.ts");
      confirmAnswer = true;
      await recordTwo();
      await stopRecording();
      assert.deepEqual(confirmations, [GONE_CONFIRM_TEXT]);
      assert.equal(flowStore.get().audioSource, "recording");
      assertDeleted();
      await recoverLast();
      assertDeleted();
    });

    it("keeps the declined recording's bytes and amount until the dock delete action", async () => {
      const { stopRecording, discardGoneRecording, recoverLast } = await import("./flow.ts");
      const sid = await recordTwo();
      await stopRecording();
      assert.equal(confirmations.length, 1);
      assert.deepEqual(pendingStore.get(), { owner: sid, producedSec: 2, pendingSec: 1 });
      assert.match(amount() ?? "", /이 기기에 남은 녹음 1초 · 보내는 중/);
      assert.equal(jobs.get(sid)?.produced, 2);
      assert.equal(jobs.get(sid)?.step, "chunks");
      assert.equal(await chunks.get(`${sid}:0`)!.blob.text(), "synthetic chunk 0");
      assert.equal(await chunks.get(`${sid}:1`)!.blob.text(), "synthetic chunk 1");
      await discardGoneRecording();
      assertDeleted();
      await recoverLast();
      assertDeleted();
    });

    it("clears the matching amount even if the saved job disappeared before dock deletion", async () => {
      const { stopRecording, discardGoneRecording } = await import("./flow.ts");
      const sid = await recordTwo();
      await stopRecording();
      jobs.delete(sid);
      assert.equal(chunks.size, 2);
      assert.equal(pendingStore.get().pendingSec, 1);
      await discardGoneRecording(sid);
      assertDeleted();
    });

    for (const deletion of ["delJob", "delChunks"] as const) {
      it(`retains the amount and original bytes when ${deletion} fails, then clears them after retry`, async () => {
        const { stopRecording, discardGoneRecording, recoverLast } = await import("./flow.ts");
        const sid = await recordTwo();
        await stopRecording();
        const metadata = structuredClone(jobs.get(sid));
        const originalDelete = outbox[deletion];
        let fail = true;
        mock.method(outbox, deletion, async (key: string) => {
          if (fail) { fail = false; throw new Error("Synthetic deletion failure"); }
          return originalDelete(key);
        });
        await assert.rejects(discardGoneRecording(sid), /Synthetic deletion failure/);
        assert.deepEqual(pendingStore.get(), { owner: sid, producedSec: 2, pendingSec: 1 });
        assert.match(amount() ?? "", /이 기기에 남은 녹음 1초 · 보내는 중/);
        assert.equal(await chunks.get(`${sid}:0`)!.blob.text(), "synthetic chunk 0");
        assert.equal(await chunks.get(`${sid}:1`)!.blob.text(), "synthetic chunk 1");
        if (deletion === "delJob") assert.deepEqual(jobs.get(sid), metadata);
        await discardGoneRecording(sid);
        assertDeleted();
        await recoverLast();
        assertDeleted();
      });

      for (const path of ["confirmation", "dock"] as const) {
        it(`preserves a new recording while ${path} deletion waits for ${deletion}`, async () => {
          const { startRecording, stopRecording, discardGoneRecording } = await import("./flow.ts");
          const a = await recordTwo();
          if (path === "dock") await stopRecording();
          else confirmAnswer = true;
          const deleting = signal();
          const finishDeletion = signal();
          const finishChunk = signal();
          const originalDelete = outbox[deletion];
          mock.method(outbox, deletion, async (key: string) => {
            if (key === a) { deleting.resolve(); await finishDeletion.promise; }
            return originalDelete(key);
          });
          const clearing = path === "dock" ? discardGoneRecording(a) : stopRecording();
          await deleting.promise;
          try {
            assert.equal(pendingStore.get().owner, a);
            assert.equal(pendingStore.get().pendingSec, 1, "the old amount stays until deletion finishes");
            assert.match(amount() ?? "", /이 기기에 남은 녹음 1초 · 보내는 중/);
            chunkReply = async () => { await finishChunk.promise; return ok(); };
            await startRecording();
            const b = flowStore.get().recordingSid;
            assert.ok(b && b !== a);
            (ref.rec as unknown as FakeMedia).emit("synthetic foreground chunk");
            const foreground = { ...pendingStore.get() };
            assert.deepEqual(foreground, { owner: b, producedSec: 1, pendingSec: 1 });
            finishDeletion.resolve();
            await clearing;
            assert.equal(jobs.has(a), false);
            assert.equal([...chunks.values()].some((c) => c.sid === a), false);
            assert.deepEqual(pendingStore.get(), foreground);
            assert.equal(flowStore.get().isRecording, true);
            assert.equal(jobs.get(b)?.step, "recording");
            assert.equal(await chunks.get(`${b}:0`)!.blob.text(), "synthetic foreground chunk");
            assert.match(statusBarModel({ ...flowStore.get(), pendingSec: pendingStore.get().pendingSec }).save.text,
              /이 기기에 남은 녹음 1초 · 보내는 중/);
          } finally {
            finishDeletion.resolve();
            finishChunk.resolve();
            await clearing;
            await stopRecording();
          }
        });
      }
    }

    describe("pending amounts after successful cancellation", () => {
      let discards: string[];
      let stops: number;
      let transcribes: number;
      let replies: number[];
      let discardReply: () => Promise<Response>;

      const conflict = () => Response.json({
        ok: false, block: "chunk-conflict", error: "Synthetic chunk conflict",
      }, { status: 409 });
      function assertPending(sid: string) {
        assert.deepEqual(pendingStore.get(), { owner: sid, producedSec: 2, pendingSec: 1 });
      }
      async function assertOriginalChunks(sid: string) {
        const saved = await outbox.chunks(sid);
        assert.deepEqual(saved.map((c) => ({ sid: c.sid, seq: c.seq })), [{ sid, seq: 0 }, { sid, seq: 1 }]);
        assert.equal(await saved[0].blob.text(), "synthetic chunk 0");
        assert.equal(await saved[1].blob.text(), "synthetic chunk 1");
      }
      function assertNoFinalization() {
        assert.equal(stops, 0);
        assert.equal(transcribes, 0);
      }
      async function recordTwoSettled() {
        const sid = await recordTwo();
        // Immediate fake replies and their promise continuations finish before
        // the next event-loop turn; no elapsed-time threshold drives the test.
        await nextTurn();
        assert.deepEqual(replies, [0, 1]);
        assert.equal(flowStore.get().isRecording, true);
        assertPending(sid);
        await assertOriginalChunks(sid);
        return sid;
      }

      beforeEach(() => {
        discards = [];
        stops = 0;
        transcribes = 0;
        replies = [];
        discardReply = async () => ok();
        chunkReply = async (_sid, seq) => {
          replies.push(seq);
          return seq === 1 ? conflict() : ok();
        };
        const originalFetch = globalThis.fetch;
        mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
          const u = new URL(url, "http://localhost");
          if (u.pathname.endsWith("/discard")) {
            discards.push((JSON.parse(String(init?.body)) as { session_id: string }).session_id);
            return discardReply();
          }
          if (u.pathname.endsWith("/stop")) stops += 1;
          if (u.pathname.endsWith("/transcribe")) transcribes += 1;
          return originalFetch(url, init);
        });
      });

      it("clears a cancelled recording's amount only after successful discard and cleanup", async () => {
        const { cancelRecording, recoverLast } = await import("./flow.ts");
        const sid = await recordTwoSettled();
        await cancelRecording();
        assert.deepEqual(discards, [sid]);
        assertNoFinalization();
        assertDeleted();
        await recoverLast();
        assertDeleted();
      });

      it("clears the reconstructed amount when a saved discard job resumes successfully", async () => {
        const { recoverLast } = await import("./flow.ts");
        const sid = "demo-resumed-discard";
        const saved: OutJob = {
          key: sid, sid, origin: "recording", step: "discard", produced: 2, elapsedSec: 2,
          stopBody: {}, forceShort: false, extraPaths: [], attachments: [], updatedAt: 1,
        };
        await outbox.putJob(saved);
        await outbox.putChunk({ sid, seq: 0, blob: new Blob(["synthetic chunk 0"]) });
        await outbox.putChunk({ sid, seq: 1, blob: new Blob(["synthetic chunk 1"]) });
        const discarding = signal();
        const finishDiscard = signal();
        discardReply = async () => { discarding.resolve(); await finishDiscard.promise; return ok(); };
        const resuming = recoverLast();
        await discarding.promise;
        try {
          assertPending(sid);
          assert.match(amount() ?? "", /이 기기에 남은 녹음 1초 · 보내는 중/);
          assert.deepEqual(jobs.get(sid), saved);
          await assertOriginalChunks(sid);
        } finally {
          finishDiscard.resolve();
          await resuming;
        }
        assert.deepEqual(discards, [sid]);
        assertNoFinalization();
        assertDeleted();
        await recoverLast();
        assertDeleted();
      });

      for (const checkpoint of ["discard", "delJob", "delChunks"] as const) {
        it(`keeps A's amount while ${checkpoint} waits and preserves recording B when A completes`, async () => {
          const { startRecording, cancelRecording } = await import("./flow.ts");
          const a = await recordTwoSettled();
          const waiting = signal();
          const finishA = signal();
          const sendingB = signal();
          const finishB = signal();
          if (checkpoint === "discard") {
            discardReply = async () => { waiting.resolve(); await finishA.promise; return ok(); };
          } else {
            const originalDelete = outbox[checkpoint];
            mock.method(outbox, checkpoint, async (key: string) => {
              if (key === a) { waiting.resolve(); await finishA.promise; }
              return originalDelete(key);
            });
          }
          const cancelling = cancelRecording();
          await waiting.promise;
          try {
            assertPending(a);
            assert.match(amount() ?? "", /이 기기에 남은 녹음 1초 · 보내는 중/);
            await assertOriginalChunks(a);
            chunkReply = async () => { sendingB.resolve(); await finishB.promise; return ok(); };
            await startRecording();
            const b = flowStore.get().recordingSid;
            assert.ok(b && b !== a);
            (ref.rec as unknown as FakeMedia).emit("synthetic foreground chunk");
            await sendingB.promise;
            const foreground = { ...pendingStore.get() };
            const foregroundJob = structuredClone(jobs.get(b));
            const foregroundUI = { ...flowStore.get(), backlog: [] };
            assert.deepEqual(foreground, { owner: b, producedSec: 1, pendingSec: 1 });
            assert.equal(foregroundUI.mode, "recording");
            finishA.resolve();
            await cancelling;
            assert.deepEqual(discards, [a]);
            assertNoFinalization();
            assert.deepEqual([...jobs.keys()], [b]);
            assert.deepEqual(jobs.get(b), foregroundJob);
            assert.deepEqual([...chunks.keys()], [`${b}:0`]);
            assert.equal(await chunks.get(`${b}:0`)!.blob.text(), "synthetic foreground chunk");
            assert.deepEqual(pendingStore.get(), foreground);
            assert.deepEqual({ ...flowStore.get(), backlog: [] }, foregroundUI);
            assert.equal(flowStore.get().isRecording, true);
            assert.match(statusBarModel({ ...flowStore.get(), pendingSec: pendingStore.get().pendingSec }).save.text,
              /이 기기에 남은 녹음 1초 · 보내는 중/);
          } finally {
            finishA.resolve();
            finishB.resolve();
            await cancelling;
            if (flowStore.get().isRecording) await cancelRecording();
          }
        });
      }

      it("retains a terminally refused discard's metadata, original bytes and amount across reload and retry", async () => {
        const { cancelRecording, recoverLast } = await import("./flow.ts");
        const sid = await recordTwoSettled();
        const saved = {
          ...structuredClone(jobs.get(sid)!), step: "discard" as const,
          elapsedSec: Math.max(0, flowStore.get().elapsedSec),
        };
        discardReply = async () => Response.json({
          ok: false, block: "discard-refused", error: "Synthetic discard refusal",
        }, { status: 400 });
        await cancelRecording();
        assert.deepEqual(discards, [sid]);
        assert.deepEqual(jobs.get(sid), saved);
        await assertOriginalChunks(sid);
        assertPending(sid);
        assert.match(amount() ?? "", /이 기기에 남은 녹음 1초 · 보내는 중/);
        assert.match(flowStore.get().stateText, /Synthetic discard refusal/);
        assert.equal(flowStore.get().mode, "error");
        await recoverLast();
        assert.deepEqual(discards, [sid, sid]);
        assert.deepEqual(jobs.get(sid), saved);
        await assertOriginalChunks(sid);
        assertPending(sid);
        assert.match(amount() ?? "", /이 기기에 남은 녹음 1초 · 보내는 중/);
        discardReply = async () => ok();
        await recoverLast();
        assert.deepEqual(discards, [sid, sid, sid]);
        assertNoFinalization();
        assertDeleted();
      });

      for (const deletion of ["delJob", "delChunks"] as const) {
        it(`retains the cancelled amount and original bytes when ${deletion} rejects until cleanup is retried`, async () => {
          const { cancelRecording, discardGoneRecording, recoverLast } = await import("./flow.ts");
          const sid = await recordTwoSettled();
          const saved = {
            ...structuredClone(jobs.get(sid)!), step: "discard" as const,
            elapsedSec: Math.max(0, flowStore.get().elapsedSec),
          };
          const originalDelete = outbox[deletion];
          let fail = true;
          mock.method(outbox, deletion, async (key: string) => {
            if (key === sid && fail) throw new Error("Synthetic cancellation cleanup failure");
            return originalDelete(key);
          });
          await assert.rejects(cancelRecording(), /Synthetic cancellation cleanup failure/);
          assert.deepEqual(discards, [sid]);
          assertPending(sid);
          assert.match(amount() ?? "", /이 기기에 남은 녹음 1초 · 보내는 중/);
          await assertOriginalChunks(sid);
          if (deletion === "delJob") assert.deepEqual(jobs.get(sid), saved);
          else assert.equal(jobs.has(sid), false, "job deletion completed before chunk deletion failed");
          fail = false;
          if (deletion === "delJob") await recoverLast();
          else await discardGoneRecording(sid);
          assertNoFinalization();
          assertDeleted();
          await recoverLast();
          assertDeleted();
        });
      }
    });
  });
});
