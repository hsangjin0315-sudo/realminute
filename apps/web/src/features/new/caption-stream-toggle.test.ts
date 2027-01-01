import { afterEach, before, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";

const RUN32 = "abcdef0123456789abcdef0123456789";
const SID = "cap-toggle-sid";
const ORIG = "orig@example.com";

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
  readyState = 1;
  onopen: (() => void) | null = null;
  onmessage: (event: { data: string }) => void = () => {};
  onclose: (() => void) | null = null;
  url: string;
  constructor(url: string) { this.url = url; FakeSocket.last = this; }
  send() { return true; }
  close() {}
}

function deliver(message: unknown) {
  FakeSocket.last?.onmessage({ data: JSON.stringify(message) });
}

function installStubs() {
  const storage = new Map<string, string>();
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
let closes = 0;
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

async function routeFetch(url: string): Promise<Response> {
  const path = new URL(String(url), "http://localhost").pathname;
  if (path.endsWith("/caption-input/open")) {
    opens += 1;
    return Response.json({ ok: true, run: RUN32, sample_rate: 48000 });
  }
  if (path.endsWith("/caption-input/close")) {
    closes += 1;
    return Response.json({ ok: true });
  }
  if (path.endsWith("/caption-input/frame")) return Response.json({ ok: true });
  if (path.endsWith("/captions/snapshot")) return Response.json(snapshotBody());
  if (path.endsWith("/pause")) return Response.json({ ok: true });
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
let prefMod: typeof import("../../lib/caption-stream-pref.ts");

let originalReg: Record<string, unknown>;
let initialFlow: ReturnType<typeof flowStoreMod.flowStore.get>;
let initialPast: ReturnType<typeof pastMod.pastStore.get>;
let initialLive: ReturnType<typeof liveMod.liveStore.get>;

async function until(predicate: () => boolean, timeoutMs = 10000) {
  const deadline = performance.now() + timeoutMs;
  while (!predicate() && performance.now() < deadline) {
    await new Promise((resolve) => setTimeout(resolve, 50));
  }
  assert.equal(predicate(), true);
}

async function tick(rounds = 3) {
  for (let i = 0; i < rounds; i++) await new Promise((resolve) => setTimeout(resolve, 100));
}

describe("caption stream toggle gate", () => {
  before(async () => {
    globalThis.fetch = (routeFetch as unknown) as typeof fetch;
    flowMod = await import("./flow.ts");
    pastMod = await import("../past/past-store.ts");
    flowStoreMod = await import("./flow-store.ts");
    liveMod = await import("../../lib/live.ts");
    regMod = await import("../../registry.ts");
    prefMod = await import("../../lib/caption-stream-pref.ts");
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
      ...regMod.reg.past,
      refreshSessions: async () => {},
      openDetail: mock.fn(async () => {}),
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
    prefMod.resetCaptionStreamPrefForTest();
    opens = 0;
    closes = 0;
    snapshotCursor = 0;
  });

  afterEach(async () => {
    try { await flowMod.cancelRecording(); } catch {}
    prefMod.resetCaptionStreamPrefForTest();
    mock.restoreAll();
    Object.assign(regMod.reg, originalReg);
    flowStoreMod.flowStore.set(structuredClone(initialFlow));
    pastMod.pastStore.set(structuredClone(initialPast));
    liveMod.liveStore.set(structuredClone(initialLive));
  });

  it("defaults to stream off and does not open caption input before recording", async () => {
    assert.equal(prefMod.isCaptionStreamEnabled(), false);
    await flowMod.startRecording();
    pastMod.pastStore.set({ viewSid: SID });
    await tick();
    assert.equal(flowStoreMod.flowStore.get().isRecording, true);
    assert.equal(opens, 0);
    assert.equal(flowMod.captionResults.get().kind, "hidden");
  });

  it("opens caption run when toggled on mid-recording, closes when toggled off, and reopens on toggle on", async () => {
    prefMod.setCaptionStreamEnabled(true);
    await flowMod.startRecording();
    pastMod.pastStore.set({ viewSid: SID });
    await until(() => flowMod.captionResults.get().kind === "live");
    assert.equal(opens, 1);
    assert.equal(closes, 0);

    prefMod.setCaptionStreamEnabled(false);
    await until(() => closes === 1);
    assert.equal(flowStoreMod.flowStore.get().isRecording, true);
    assert.equal(flowMod.captionResults.get().kind, "paused");

    snapshotCursor = 0;
    prefMod.setCaptionStreamEnabled(true);
    await until(() => flowMod.captionResults.get().kind === "live");
    assert.equal(opens, 2);
  });
});
