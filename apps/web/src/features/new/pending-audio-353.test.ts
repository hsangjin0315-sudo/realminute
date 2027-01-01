// #353: 녹음기는 시계가 아니라 아직 확인되지 않은 조각에서 남은 분량을 보인다.
import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { pendingAudioProgress, pendingAudioText, pendingSecOf, pendingStore } from "./pending-audio.ts";
import { statusBarModel } from "./note-view.ts";
import { outbox, type OutChunk } from "../../lib/outbox.ts";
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

describe("pending audio display (#353)", () => {
  it("covers zero, negative and extremely large values", () => {
    assert.equal(pendingAudioText(0), "보낼 음성 없음 · 모두 보냄");
    assert.equal(pendingAudioText(-5), "보낼 음성 없음 · 모두 보냄");
    assert.equal(pendingAudioText(Number.NaN), "보낼 음성 없음 · 모두 보냄");
    assert.match(pendingAudioText(180), /이 기기에 남은 녹음 .* · 보내는 중/);
    assert.match(pendingAudioText(3), /보내는 중/);
    assert.doesNotMatch(pendingAudioText(3), /[A-Za-z]/);
    // 완전한 거절 응답을 읽기 전에도 분량은 접힌다.
    assert.equal(pendingSecOf(-1), 0);
    assert.equal(pendingSecOf(1000000), 100000);
    assert.match(pendingAudioText(1000000), /보내는 중/);
  });

  it("feeds the 녹음 저장 donut from confirmed counts", () => {
    assert.deepEqual(pendingAudioProgress(10, 4), { done: 6, total: 10 });
    assert.deepEqual(pendingAudioProgress(10, 0), { done: 10, total: 10 });
    assert.equal(pendingAudioProgress(0, 0), null);
    assert.equal(pendingAudioProgress(null, 3), null);
    assert.deepEqual(pendingAudioProgress(5, -2), { done: 5, total: 5 });
  });

  it("shows the pending amount in the save slot, and all-sent at zero", () => {
    const base = { isRecording: true, stateText: "녹음 중", micText: "", recNotice: "" };
    assert.match(statusBarModel({ ...base, pendingSec: 180 }).save.text, /이 기기에 남은 녹음 .* · 보내는 중/);
    assert.equal(statusBarModel({ ...base, pendingSec: 180 }).save.tone, "progress");
    assert.equal(statusBarModel({ ...base, pendingSec: 0 }).save.text, "보낼 음성 없음 · 모두 보냄");
    // 모르면 옛 문구를 유지한다.
    assert.equal(statusBarModel(base).save.text, "녹음이 저장되고 있습니다");
  });
});

describe("recorder pending with a fake outbox (#353)", () => {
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

  it("counts produced chunks from the fake outbox and clears on ack", async () => {
    const { startRecording, stopRecording } = await import("./flow.ts");
    const chunks = new Map<number, OutChunk>();
    mock.method(outbox, "putChunk", async (c: OutChunk) => { chunks.set(c.seq, c); return undefined; });
    mock.method(outbox, "chunks", async () => [...chunks.values()]);
    mock.method(outbox, "chunkInventory", async () => [...chunks.values()]);
    mock.method(outbox, "putJob", async () => undefined);
    mock.method(outbox, "delJob", async () => undefined);
    mock.method(outbox, "delChunks", async () => undefined);
    const sent: number[] = [];
    mock.method(globalThis, "fetch", async (url: string) => {
      const u = new URL(url, "http://localhost");
      if (u.pathname.endsWith("/chunk")) {
        sent.push(Number(u.searchParams.get("seq")));
        // 완전한 거절 응답: 본문을 읽기 전 상태로 판단한다.
        if (Number(u.searchParams.get("seq")) === 1) {
          return Response.json({ ok: false, block: "chunk-conflict", error: "Demo conflict" }, { status: 409 });
        }
        return Response.json({ ok: true });
      }
      if (u.pathname.endsWith("/start")) return Response.json({ ok: true, session_id: "pending-demo" });
      if (u.pathname.endsWith("/stop")) return Response.json({ ok: false, block: "demo-refused", error: "Demo refused stop" }, { status: 400 });
      if (u.pathname.endsWith("/transcribe")) return Response.json({ ok: true, done: true });
      return Response.json({ ok: true });
    });
    await startRecording();
    (ref.rec as unknown as FakeMedia).emit("c0");
    (ref.rec as unknown as FakeMedia).emit("c1");
    (ref.rec as unknown as FakeMedia).emit("c2");
    for (let i = 0; i < 200 && (sent.length !== 3 || pendingStore.get().pendingSec !== 1); i++) await wait();
    // 3개를 만들고 1개가 거절(409)되면 그 조각은 서버가 받지 못했으므로 기다림에 남는다.
    // 마침도 막히는 만큼 독은 남은 분량을 계속 보인다.
    assert.equal(pendingStore.get().producedSec, 3);
    assert.equal(pendingStore.get().pendingSec, 1);
    assert.deepEqual([...sent].sort((a, b) => a - b), [0, 1, 2]);
    const m = statusBarModel({ ...flowStore.get(), pendingSec: pendingStore.get().pendingSec });
    assert.match(m.save.text, /이 기기에 남은 녹음 .* · 보내는 중/);
    assert.equal(chunks.size, 3, "fake outbox keeps the originals for stop recovery");
    await stopRecording();
  });

  it("falls back to sequential sends when the cloud bundle is refused", async () => {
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
          // 묶음 거절: 본문 전체를 읽기 전 상태로 판단한다.
          return Response.json({ ok: false, block: "batch-too-large", error: "Demo bundle too large" }, { status: 413 });
        }
        const single = path.match(/\/parts\/(\d+)$/);
        if (init?.method === "PUT" && single) {
          singles.push(Number(single[1]));
          return Response.json({ ok: true, seq: Number(single[1]) });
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
      await stopRecording();
      for (let i = 0; i < 100 && !sealed; i++) await wait(20);
      assert.ok(bundles >= 1, "the bundle was tried");
      assert.deepEqual([...singles].sort((a, b) => a - b), [0, 1, 2, 3, 4, 5, 6, 7, 8, 9]);
      assert.equal(pendingStore.get().pendingSec, 0, "settled chunks leave inflight one by one");
      const m = statusBarModel({ ...flowStore.get(), pendingSec: pendingStore.get().pendingSec });
      assert.match(m.save.text, /모두 보냄/);
    } finally {
      forgetIntake();
    }
  });
});
