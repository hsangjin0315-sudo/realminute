import { afterEach, before, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { createCaptionInput } from "../../lib/caption-input.ts";
import type { Session } from "../../types.ts";

const RUN32 = "abcdef0123456789abcdef0123456789";
const SID = "cap-sid";
const ORIG = "orig@example.com";
const OTHER = "other@example.com";

describe("caption input isolates synchronous capture failures", () => {
  it("a throwing AudioContext ends the caption quietly without escaping update", () => {
    const events: Array<{ kind: string; reason?: string; generation?: AbortSignal }> = [];
    const input = createCaptionInput({ enabled: true, onChange: (event) => { events.push(event as { kind: string }); } });
    const stream = { getAudioTracks: () => [] } as unknown as MediaStream;
    const descriptor = Object.getOwnPropertyDescriptor(globalThis, "AudioContext");
    try {
      delete (globalThis as Record<string, unknown>).AudioContext;
      assert.doesNotThrow(() => input.update({ kind: "recording", stream, sid: SID }));
    } finally {
      if (descriptor) Object.defineProperty(globalThis, "AudioContext", descriptor);
    }
    assert.equal(events.length, 1);
    assert.equal(events[0].kind, "empty");
    assert.equal(events[0].reason, "unavailable");
    assert.equal(events[0].generation?.aborted, true);
    input.close();
  });

  it("a throwing caption callback never escapes update", () => {
    const input = createCaptionInput({ enabled: true, onChange: () => { throw new Error("synthetic callback fault"); } });
    const stream = { getAudioTracks: () => [] } as unknown as MediaStream;
    const descriptor = Object.getOwnPropertyDescriptor(globalThis, "AudioContext");
    try {
      delete (globalThis as Record<string, unknown>).AudioContext;
      assert.doesNotThrow(() => input.update({ kind: "recording", stream, sid: SID }));
      assert.doesNotThrow(() => input.update({ kind: "paused" }));
    } finally {
      if (descriptor) Object.defineProperty(globalThis, "AudioContext", descriptor);
    }
    assert.doesNotThrow(() => input.close());
  });
});

function fakeTrack() {
  return {
    kind: "audio", label: "", muted: false, enabled: true, readyState: "live",
    stop() {}, getSettings: () => ({}), addEventListener() {}, removeEventListener() {},
  };
}

function fakeStream() {
  const tracks = [fakeTrack()];
  return { getTracks: () => tracks, getAudioTracks: () => tracks };
}

class FakeRecorder {
  state = "inactive";
  ondataavailable: ((event: { data: Blob }) => void) | null = null;
  onstop: (() => void) | null = null;
  onerror: (() => void) | null = null;
  stream: unknown;
  constructor(stream: unknown) { this.stream = stream; }
  static isTypeSupported() { return true; }
  start() { this.state = "recording"; }
  pause() { if (this.state === "recording") this.state = "paused"; }
  resume() { if (this.state === "paused") this.state = "recording"; }
  stop() { this.state = "inactive"; queueMicrotask(() => this.onstop?.()); }
  requestData() {}
}

class FakeAudioContext {
  sampleRate = 48000;
  state = "running";
  destination = {};
  resume() { return Promise.resolve(true); }
  close() { return Promise.resolve(); }
  createMediaStreamSource() { return { connect() {} }; }
  createAnalyser() {
    return {
      fftSize: 256,
      getFloatTimeDomainData(array: Float32Array) { array.fill(0); },
      getByteTimeDomainData(array: Uint8Array) { array.fill(128); },
    };
  }
  get audioWorklet() { return { addModule: async () => {} }; }
}

class FakeWorkletNode {
  port = { postMessage() {}, close() {}, onmessage: null as null | ((event: { data: unknown }) => void) };
  onprocessorerror: null | (() => void) = null;
  constructor() {}
  connect() {}
  disconnect() {}
}

class FakeSocket {
  static OPEN = 1;
  static CONNECTING = 0;
  static last: FakeSocket | null = null;
  static instances: FakeSocket[] = [];
  readyState = 1;
  onopen: (() => void) | null = null;
  onmessage: (event: { data: string }) => void = () => {};
  onclose: (() => void) | null = null;
  url: string;
  constructor(url: string) { this.url = url; FakeSocket.last = this; FakeSocket.instances.push(this); }
  send() { return true; }
  close() {}
}

function deliver(message: unknown) {
  FakeSocket.last?.onmessage({ data: JSON.stringify(message) });
}

function installStubs() {
  const storage = new Map<string, string>([["rm-caption-stream-enabled-v1", "1"]]);
  Object.defineProperty(globalThis, "localStorage", { configurable: true, writable: true, value: {
    getItem: (key: string) => storage.get(key) ?? null,
    setItem: (key: string, value: string) => { storage.set(key, value); },
    removeItem: (key: string) => { storage.delete(key); },
    clear: () => storage.clear(),
    get length() { return storage.size; },
    key: (index: number) => [...storage.keys()][index] ?? null,
  } });
  Object.defineProperty(globalThis, "document", { configurable: true, writable: true, value: {
    getElementById: (id: string) => (id === "app" ? { dataset: { captionInput: "1" } } : null),
    querySelector: () => null,
    addEventListener() {},
    removeEventListener() {},
    hidden: false,
    visibilityState: "visible",
  } });
  Object.defineProperty(globalThis, "window", { configurable: true, writable: true, value: {
    setTimeout: (fn: (...args: unknown[]) => void, ms?: number, ...args: unknown[]) => setTimeout(fn, ms ?? 0, ...args),
    clearTimeout: (id: ReturnType<typeof setTimeout>) => clearTimeout(id),
    setInterval: () => 0,
    clearInterval: () => {},
    addEventListener() {},
    removeEventListener() {},
    confirm: () => false,
  } });
  Object.defineProperty(globalThis, "navigator", { configurable: true, writable: true, value: {
    onLine: true,
    mediaDevices: { getUserMedia: async () => fakeStream(), enumerateDevices: async () => [] },
  } });
  Object.defineProperty(globalThis, "location", { configurable: true, writable: true, value: { protocol: "http:", host: "127.0.0.1:9", hash: "" } });
  Object.defineProperty(globalThis, "WebSocket", { configurable: true, writable: true, value: FakeSocket });
  Object.defineProperty(globalThis, "MediaRecorder", { configurable: true, writable: true, value: FakeRecorder });
  Object.defineProperty(globalThis, "AudioContext", { configurable: true, writable: true, value: FakeAudioContext });
  Object.defineProperty(globalThis, "AudioWorkletNode", { configurable: true, writable: true, value: FakeWorkletNode });
  const urlCtor = globalThis.URL as unknown as Record<string, unknown>;
  urlCtor.createObjectURL = () => "blob:fake";
  urlCtor.revokeObjectURL = () => {};
}

installStubs();

let opens = 0;
let hangPause = false;
let refusePause = false;
let pauseRelease: (() => void) | null = null;
let snapshotCursor = 0;

function snapshotBody() {
  snapshotCursor += 1;
  const first = snapshotCursor === 1;
  return {
    ok: true,
    snapshot: {
      session_id: SID, run: RUN32, sample_rate: 48000, cursor: snapshotCursor,
      reset: first, evicted_through: 0, state: { status: "active", input_gaps: 0 },
      finals: [],
      partial: { id: 1, revision: 1, kind: "partial", text: "합성", first_seq: 0, last_seq: 0, start_sample: 0, end_sample: 480 },
    },
  };
}

async function routeFetch(url: string, _init?: RequestInit): Promise<Response> {
  const path = new URL(String(url), "http://localhost").pathname;
  if (path.endsWith("/caption-input/open")) { opens += 1; return Response.json({ ok: true, run: RUN32, sample_rate: 48000 }); }
  if (path.endsWith("/caption-input/close") || path.endsWith("/caption-input/frame")) return Response.json({ ok: true });
  if (path.endsWith("/captions/snapshot")) return Response.json(snapshotBody());
  if (path.endsWith("/pause")) {
    if (hangPause) await new Promise<void>((resolve) => { pauseRelease = resolve; });
    if (refusePause) return Response.json({ ok: false, error: "refused" }, { status: 400 });
    return Response.json({ ok: true });
  }
  if (path.endsWith("/start")) return Response.json({ ok: true, session_id: SID });
  if (path.endsWith("/session")) {
    return Response.json({ ok: true, session: { session_id: SID, title: "t", status: "recording", owner: ORIG, note_revision: "rev1" } });
  }
  return Response.json({ ok: true });
}

let flowMod: typeof import("./flow.ts");
let pastMod: typeof import("../past/past-store.ts");
let flowStoreMod: typeof import("./flow-store.ts");
let liveMod: typeof import("../../lib/live.ts");
let regMod: typeof import("../../registry.ts");
let originalReg: Record<string, unknown>;
let initialFlow: ReturnType<typeof flowStoreMod.flowStore.get>;
let initialPast: ReturnType<typeof pastMod.pastStore.get>;
let initialLive: ReturnType<typeof liveMod.liveStore.get>;

async function untilLive(timeoutMs = 10000) {
  const deadline = performance.now() + timeoutMs;
  while (flowMod.captionResults.get().kind !== "live" && performance.now() < deadline) {
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  assert.equal(flowMod.captionResults.get().kind, "live");
}

async function tick(rounds = 2) {
  for (let i = 0; i < rounds; i++) await new Promise((resolve) => setTimeout(resolve, 150));
}

function selectedOf(owner: string, revision: string): Session {
  return { session_id: SID, title: "t", status: "recording", owner, note_revision: revision } as unknown as Session;
}

describe("caption start qualification and fences", () => {
  before(async () => {
    globalThis.fetch = (routeFetch as unknown) as typeof fetch;
    flowMod = await import("./flow.ts");
    pastMod = await import("../past/past-store.ts");
    flowStoreMod = await import("./flow-store.ts");
    liveMod = await import("../../lib/live.ts");
    regMod = await import("../../registry.ts");
    originalReg = { ...regMod.reg };
    initialFlow = structuredClone(flowStoreMod.flowStore.get());
    initialPast = structuredClone(pastMod.pastStore.get());
    initialLive = structuredClone(liveMod.liveStore.get());
    liveMod.startLive();
    FakeSocket.last?.onopen?.();
    deliver({ t: "hello", me: null, sessions: [] });
  });

  beforeEach(() => {
    Object.assign(regMod.reg, originalReg);
    regMod.reg.past = {
      ...regMod.reg.past, refreshSessions: async () => {}, openDetail: mock.fn(async () => {}),
      openLocal: async () => { pastMod.pastStore.set({ viewSid: null, localView: true }); },
    };
    regMod.reg.wsPast = {
      sid: () => SID, bind: () => {},
      reveal: mock.fn(), hide: mock.fn(), onStageChange: mock.fn(),
      refreshChat: async () => {}, refreshDoc: async () => {}, refreshWikiStatus: async () => {},
    };
    flowStoreMod.flowStore.set(structuredClone(initialFlow));
    pastMod.pastStore.set(structuredClone(initialPast));
    liveMod.liveStore.set(structuredClone(initialLive));
    opens = 0;
    snapshotCursor = 0;
    hangPause = false;
    refusePause = false;
    pauseRelease = null;
  });

  afterEach(async () => {
    hangPause = false;
    refusePause = false;
    pauseRelease?.();
    pauseRelease = null;
    try { await flowMod.cancelRecording(); } catch {}
    mock.restoreAll();
    Object.assign(regMod.reg, originalReg);
    flowStoreMod.flowStore.set(structuredClone(initialFlow));
    pastMod.pastStore.set(structuredClone(initialPast));
    liveMod.liveStore.set(structuredClone(initialLive));
  });

  it("a resume ack never opens a run early or into a hidden view", async () => {
    await flowMod.startRecording();
    assert.equal(flowStoreMod.flowStore.get().isRecording, true);
    pastMod.pastStore.set({ viewSid: SID });
    await untilLive();
    const opened = opens;
    assert.ok(opened >= 1);
    flowMod.pauseRecording();
    assert.equal(flowMod.captionResults.get().kind, "paused");
    hangPause = true;
    flowMod.resumeRecording();
    assert.equal(flowMod.captionResults.get().kind, "paused");
    pastMod.pastStore.set({ viewSid: SID });
    await tick(3);
    assert.equal(flowMod.captionResults.get().kind, "paused");
    assert.equal(opens, opened);
    pastMod.pastStore.set({ viewSid: "other-meeting" });
    await tick(2);
    assert.equal(flowMod.captionResults.get().kind, "paused");
    pauseRelease?.();
    hangPause = false;
    await tick(3);
    assert.equal(flowMod.captionResults.get().kind, "paused");
    assert.equal(opens, opened);
  });

  it("a successful resume ack restarts captions without another view notification", async () => {
    await flowMod.startRecording();
    pastMod.pastStore.set({ viewSid: SID });
    await untilLive();
    const opened = opens;
    flowMod.pauseRecording();
    await tick(2);
    hangPause = true;
    flowMod.resumeRecording();
    await tick(2);
    assert.equal(flowStoreMod.flowStore.get().paused, false);
    assert.equal(flowMod.captionResults.get().kind, "paused");
    assert.equal(opens, opened);
    hangPause = false;
    pauseRelease?.();
    await untilLive(1500);
    assert.equal(opens, opened + 1);
  });

  it("waits for the cloud resume on this meeting and cancels a pending retry on view change", async () => {
    const intake = await import("../../lib/intake.ts");
    const clock = window.setTimeout;
    mock.method(window, "setTimeout", (...[fn, ms, ...args]: Parameters<typeof clock>) =>
      clock(fn, ms === 15000 ? 0 : ms, ...args));
    localStorage.setItem("realminute-intake", JSON.stringify({
      url: "https://intake.example", key: "synthetic", expiresAt: Date.now() / 1000 + 86400, record: true,
    }));
    let relayResumeId: string | null = null;
    let relayApplied: string | null = null;
    const attempts: string[] = [];
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const path = new URL(String(url), "http://localhost").pathname;
      if (path.startsWith("/intake/v1/items/")) {
        if (path.endsWith("/pause") && typeof init?.body === "string") {
          const body = JSON.parse(init.body);
          if (body.paused === false && typeof body.relay_resume_id === "string") {
            relayResumeId = body.relay_resume_id;
            return Response.json({ ok: true, relay_resume_id: relayResumeId });
          }
        }
        return Response.json({ ok: true, session_id: SID, parts: [], done: true });
      }
      if (path.endsWith("/caption-input/open") && typeof init?.body === "string") {
        const body = JSON.parse(init.body);
        if (typeof body.relay_resume_id === "string") {
          attempts.push(body.relay_resume_id);
          assert.equal(body.session_id, SID);
          if (body.relay_resume_id !== relayApplied) {
            return Response.json({ ok: false, block: "caption-resume-pending" }, { status: 409 });
          }
          snapshotCursor = 0;
        }
      }
      return routeFetch(url, init);
    });
    try {
      await flowMod.startRecording();
      await tick();
      assert.equal(flowStoreMod.flowStore.get().recordingSid, SID);
      pastMod.pastStore.set({ viewSid: SID, localView: false });
      await untilLive();
      const opened = opens;
      flowMod.pauseRecording();
      flowMod.resumeRecording();
      await tick();
      assert.ok(relayResumeId);
      assert.deepEqual(attempts, [relayResumeId]);
      assert.equal(opens, opened);
      assert.equal(flowMod.captionResults.get().kind, "waiting");
      relayApplied = relayResumeId;
      await untilLive(2000);
      assert.deepEqual(attempts, [relayResumeId, relayResumeId]);
      assert.equal(opens, opened + 1);

      flowMod.pauseRecording();
      flowMod.resumeRecording();
      await tick();
      assert.notEqual(relayResumeId, relayApplied);
      assert.equal(attempts.length, 3);
      pastMod.pastStore.set({ viewSid: "other-meeting" });
      relayApplied = relayResumeId;
      await tick(8);
      assert.equal(attempts.length, 3);
      assert.equal(opens, opened + 1);
    } finally {
      await flowMod.cancelRecording();
      intake.forgetIntake();
    }
  });

  it("a known owner or revision change retires the caption immediately", async () => {
    await flowMod.startRecording();
    pastMod.pastStore.set({ viewSid: SID, selected: selectedOf(ORIG, "rev1") });
    await untilLive();
    liveMod.rememberLiveNote(SID, "rev1");
    deliver({ t: "session", session: { session_id: SID, status: "recording", owner: OTHER, note_revision: "rev1" } });
    await tick(2);
    assert.equal(flowMod.captionResults.get().kind, "paused");
    deliver({ t: "session", session: { session_id: SID, status: "recording", owner: ORIG, note_revision: "rev1" } });
    pastMod.pastStore.set({ viewSid: "other-meeting" });
    pastMod.pastStore.set({ viewSid: SID });
    await untilLive();
    deliver({ t: "session", session: { session_id: SID, status: "recording", owner: ORIG, note_revision: "rev2" } });
    await tick(2);
    assert.equal(flowMod.captionResults.get().kind, "paused");
  });

  it("a refused pause request never treats initial sent=false as resume ack", async () => {
    await flowMod.startRecording();
    pastMod.pastStore.set({ viewSid: SID });
    await untilLive();
    const opened = opens;
    refusePause = true;
    flowMod.pauseRecording();
    await tick(2);
    assert.equal(flowMod.captionResults.get().kind, "paused");
    flowMod.resumeRecording();
    await tick(3);
    assert.equal(flowStoreMod.flowStore.get().paused, false);
    assert.equal(flowMod.captionResults.get().kind, "paused");
    assert.equal(opens, opened);
  });
});
