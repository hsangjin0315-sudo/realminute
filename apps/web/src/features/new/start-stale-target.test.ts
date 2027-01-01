import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { reg } from "../../registry.ts";
import { liveStore } from "../../lib/live.ts";
import { recordingJoinChoice } from "../../lib/recording-join.ts";
import { flowStore } from "./flow-store.ts";
import { attachStore, cancelRecording, startRecording, stopRecording } from "./flow.ts";

const originalReg = { ...reg };
const initialFlow = structuredClone(flowStore.get());
const initialLive = structuredClone(liveStore.get());
const keys = ["window", "navigator", "localStorage", "MediaRecorder"] as const;
const descriptors = keys.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));
function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}
class Track {
  readyState = "live";
  stop() { this.readyState = "ended"; }
  addEventListener() {}
  removeEventListener() {}
}
class Stream {
  track = new Track();
  getTracks() { return [this.track]; }
  getAudioTracks() { return this.getTracks(); }
}
class Recorder {
  state = "recording";
  onstop: (() => void) | null = null;
  start() {}
  stop() { this.state = "inactive"; this.onstop?.(); }
}
const TARGET = "synthetic-target";
const JOIN = "synthetic-join";
const GHOST = "synthetic-ghost";
const READY = { session_id: TARGET, status: "recording", recording_source: "portal_recording", backup_sources: [] };
const READY_GHOST = { session_id: GHOST, status: "recording", recording_source: "portal_recording", backup_sources: [] };
const INVALID = { session_id: TARGET, status: "completed", recording_source: "portal_recording", backup_sources: [] };
const INVALID_GHOST = { session_id: GHOST, status: "completed", recording_source: "portal_recording", backup_sources: [] };
const isSessionGet = (url: string) => {
  try { return new URL(url, "http://localhost").pathname === "/api/meetings/session"; } catch { return false; }
};
let streams: Stream[];
let starts: number;
let gates: ReturnType<typeof deferred<Response>>[];
let sessionGets: number;
let openDetails: unknown[][];
let stopSpy: ReturnType<typeof mock.method> | null;
const flush = async (n = 25) => { for (let i = 0; i < n; i++) await new Promise((r) => setImmediate(r)); };
const until = async (ok: () => boolean) => {
  for (let i = 0; i < 400 && !ok(); i++) await new Promise((r) => setImmediate(r));
  assert.ok(ok(), "condition not reached");
};
const sessionJson = (session: unknown) => Response.json({ ok: true, session });
describe("stale target-read ownership", () => {
  beforeEach(() => {
    Object.assign(reg, { ...originalReg, past: { ...originalReg.past, refreshSessions: async () => {}, openDetail: async (...args: unknown[]) => { openDetails.push(args); } } });
    flowStore.set(structuredClone(initialFlow));
    liveStore.set(structuredClone(initialLive));
    attachStore.set({ items: [] });
    streams = []; starts = 0; gates = []; sessionGets = 0; openDetails = [];
    const storage = new Map<string, string>();
    const values = {
      window: { setTimeout: (fn: () => void, ms: number) => { const timer = setTimeout(fn, ms); timer.unref(); return timer; }, clearTimeout, setInterval: () => 0, clearInterval, addEventListener() {}, removeEventListener() {} },
      localStorage: { getItem: (k: string) => storage.get(k) ?? null, setItem: (k: string, v: string) => storage.set(k, v), removeItem: (k: string) => storage.delete(k) },
      navigator: { onLine: true, mediaDevices: { getUserMedia: async () => { const stream = new Stream(); streams.push(stream); return stream; } } },
      MediaRecorder: class extends Recorder {},
    };
    keys.forEach((key) => Object.defineProperty(globalThis, key, { configurable: true, value: values[key] }));
    stopSpy = mock.method(Track.prototype, "stop");
    mock.method(globalThis, "fetch", async (url: string) => {
      if (isSessionGet(url)) {
        sessionGets++;
        const gate = gates.shift();
        if (gate) return gate.promise;
        return sessionJson(null);
      }
      if (url.includes("/start")) {
        starts++;
        return Response.json({ ok: true, session_id: `synthetic-start-${starts}` });
      }
      return Response.json({ ok: true });
    });
  });
  afterEach(async () => {
    await cancelRecording();
    recordingJoinChoice.set({ pending: null });
    mock.restoreAll();
    stopSpy = null;
    Object.assign(reg, originalReg);
    liveStore.set(structuredClone(initialLive));
    keys.forEach((key, i) => {
      const descriptor = descriptors[i];
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else Reflect.deleteProperty(globalThis, key);
    });
  });
  for (const validity of ["invalid", "valid"] as const) {
    it(`P1 late final GET (${validity}) touches nothing after cancel`, async () => {
      const first = deferred<Response>();
      const second = deferred<Response>();
      gates.push(first, second);
      const reply = validity === "valid" ? READY : INVALID;
      const old = startRecording(TARGET);
      await until(() => sessionGets === 1);
      first.resolve(sessionJson(READY));
      await until(() => streams.length === 1 && sessionGets === 2);
      await cancelRecording();
      assert.equal(streams[0].track.readyState, "ended");
      const stopsAfterCancel = stopSpy!.mock.calls.length;
      const fresh = startRecording();
      await fresh;
      assert.equal(starts, 1);
      assert.equal(flowStore.get().isRecording, true);
      const sid = flowStore.get().recordingSid;
      assert.equal(streams[1].track.readyState, "live");
      const navigated = openDetails.length;
      second.resolve(sessionJson(reply));
      await old;
      await flush();
      assert.equal(starts, 1, "stale valid reply must not POST");
      assert.equal(flowStore.get().recordingSid, sid);
      assert.equal(flowStore.get().stateText, "녹음 중");
      assert.equal(openDetails.length, navigated, "stale reply must not navigate");
      assert.equal(streams[1].track.readyState, "live");
      assert.equal(stopSpy!.mock.calls.length, stopsAfterCancel, "stale invalid cleanup must not stop again");
    });
    it(`P2 late chooser GET (${validity}) touches nothing after cancel`, async () => {
      liveStore.set({ ...liveStore.get(), sessions: { [JOIN]: { session_id: JOIN, status: "recording", recording_source: "portal_recording", backup_sources: [] } } });
      const gate = deferred<Response>();
      gates.push(gate);
      const reply = validity === "valid" ? READY_GHOST : INVALID_GHOST;
      const old = startRecording();
      await until(() => recordingJoinChoice.get().pending !== null);
      recordingJoinChoice.get().pending!.choose({ record: GHOST });
      await until(() => sessionGets === 1);
      await cancelRecording();
      const stopsAfterCancel = stopSpy!.mock.calls.length;
      const fresh = startRecording();
      await until(() => recordingJoinChoice.get().pending !== null);
      recordingJoinChoice.get().pending!.choose("separate");
      await fresh;
      assert.equal(starts, 1);
      const sid = flowStore.get().recordingSid;
      assert.equal(streams.length, 1);
      const navigated = openDetails.length;
      gate.resolve(sessionJson(reply));
      await old;
      await flush();
      assert.equal(starts, 1, "stale valid reply must not POST");
      assert.equal(streams.length, 1, "stale reply must not open a microphone");
      assert.equal(flowStore.get().recordingSid, sid);
      assert.equal(openDetails.length, navigated, "stale reply must not navigate");
      assert.equal(stopSpy!.mock.calls.length, stopsAfterCancel);
    });
  }
  it("P2 fresh sid choice still navigates without recording", async () => {
    liveStore.set({ ...liveStore.get(), sessions: { [JOIN]: { session_id: JOIN, status: "recording", recording_source: "portal_recording", backup_sources: [] } } });
    const fresh = startRecording();
    await until(() => recordingJoinChoice.get().pending !== null);
    recordingJoinChoice.get().pending!.choose("other-sid");
    await fresh;
    assert.deepEqual(openDetails, [["other-sid"]]);
    assert.equal(streams.length, 0);
    assert.equal(starts, 0);
  });
  it("P2 fresh record choice still records with one POST", async () => {
    liveStore.set({ ...liveStore.get(), sessions: { [JOIN]: { session_id: JOIN, status: "recording", recording_source: "portal_recording", backup_sources: [] } } });
    const fresh = startRecording();
    await until(() => recordingJoinChoice.get().pending !== null);
    recordingJoinChoice.get().pending!.choose({ record: JOIN });
    await fresh;
    assert.equal(starts, 1);
    assert.equal(streams.length, 1);
    assert.equal(flowStore.get().isRecording, true);
  });
  it("P1 successor microphone released through public stop after stale invalid reply", async () => {
    const first = deferred<Response>();
    const second = deferred<Response>();
    gates.push(first, second);
    const old = startRecording(TARGET);
    await until(() => sessionGets === 1);
    first.resolve(sessionJson(READY));
    await until(() => streams.length === 1 && sessionGets === 2);
    await cancelRecording();
    const fresh = startRecording();
    await fresh;
    assert.equal(starts, 1);
    const navigated = openDetails.length;
    second.resolve(sessionJson(INVALID));
    await old;
    await flush();
    assert.equal(openDetails.length, navigated, "stale reply must not navigate");
    const stopsBefore = stopSpy!.mock.calls.length;
    await stopRecording();
    assert.equal(stopSpy!.mock.calls.length, stopsBefore + 1, "public stop must release the successor microphone");
    assert.equal(streams[1].track.readyState, "ended");
    assert.equal(flowStore.get().isRecording, false);
  });
});
