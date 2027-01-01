import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { reg } from "../../registry.ts";
import { flowStore } from "./flow-store.ts";
import { attachStore, cancelRecording, startRecording } from "./flow.ts";

const originalReg = { ...reg };
const initial = structuredClone(flowStore.get());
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
  getAudioTracks() { if (failSetup) throw new Error("synthetic setup failure"); return this.getTracks(); }
}
class Recorder {
  state = "recording";
  onstop: (() => void) | null = null;
  start() {}
  stop() { this.state = "inactive"; this.onstop?.(); }
}
let streams: Stream[];
let starts: number;
let failMic = false;
let failRecorder = false;
let failSetup = false;
let response: ReturnType<typeof deferred<Response>> | null;
async function untilStart() {
  for (let n = 0; n < 30 && starts === 0; n++) await new Promise((r) => setImmediate(r));
  assert.equal(starts, 1);
}
describe("recording start ownership", () => {
  beforeEach(() => {
    Object.assign(reg, { ...originalReg, past: { ...originalReg.past, refreshSessions: async () => {}, openDetail: async () => {} } });
    flowStore.set(structuredClone(initial));
    attachStore.set({ items: [] });
    streams = []; starts = 0; failMic = false; failRecorder = false; failSetup = false; response = null;
    const storage = new Map<string, string>();
    const values = {
      window: { setTimeout: (fn: () => void, ms: number) => { const timer = setTimeout(fn, ms); timer.unref(); return timer; }, clearTimeout, setInterval: () => 0, clearInterval, addEventListener() {}, removeEventListener() {} },
      localStorage: { getItem: (k: string) => storage.get(k) ?? null, setItem: (k: string, v: string) => storage.set(k, v), removeItem: (k: string) => storage.delete(k) },
      navigator: { onLine: true, mediaDevices: { getUserMedia: async () => {
        if (failMic) throw new DOMException("synthetic denied", "NotAllowedError");
        const stream = new Stream(); streams.push(stream); return stream;
      } } },
      MediaRecorder: class extends Recorder { constructor() { super(); if (failRecorder) throw new Error("synthetic recorder failure"); } },
    };
    keys.forEach((key) => Object.defineProperty(globalThis, key, { configurable: true, value: values[key] }));
    mock.method(globalThis, "fetch", async (url: string) => {
      if (url.includes("/start")) {
        starts++;
        return response ? response.promise : Response.json({ ok: true, session_id: `synthetic-start-${starts}` });
      }
      return Response.json({ ok: true });
    });
  });
  afterEach(async () => {
    await cancelRecording();
    mock.restoreAll();
    Object.assign(reg, originalReg);
    keys.forEach((key, i) => {
      const descriptor = descriptors[i];
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else Reflect.deleteProperty(globalThis, key);
    });
  });
  it("claims start synchronously and sends one request while acceptance is delayed", async () => {
    response = deferred<Response>();
    const first = startRecording();
    const starting = { ...flowStore.get() };
    const second = startRecording("synthetic-backup");
    await untilStart();
    response.resolve(Response.json({ ok: true, session_id: "synthetic-first" }));
    await Promise.all([first, second]);
    assert.equal(starts, 1);
    assert.equal(starting.recStartDisabled, true);
    assert.equal(starting.stateText, "녹음 준비 중…");
    assert.equal(streams.length, 1);
    assert.equal(flowStore.get().isRecording, true);
    assert.equal(flowStore.get().recordingSid, "synthetic-first");
  });
  const file = (id: string, attachmentId: string) => ({ id, file: new File(["synthetic"], `${id}.txt`), status: attachmentId ? "done" as const : "failed" as const, error: attachmentId ? "" : "synthetic", attachmentId });
  it("keeps files picked for the next recording without asking", async () => {
    let asked = 0;
    Object.assign(window, { confirm: () => { asked++; return false; } });
    attachStore.set({ items: [file("picked", "")] });
    await startRecording();
    assert.equal(asked, 0);
    assert.deepEqual(attachStore.get().items.map((p) => [p.id, p.status, p.error]), [["picked", "pending", ""]]);
  });
  it("leaves files already sent to an earlier meeting behind", async () => {
    attachStore.set({ items: [file("sent", "inputs/attachments/sent.txt"), file("picked", "")] });
    await startRecording();
    assert.deepEqual(attachStore.get().items.map((p) => p.id), ["picked"]);
  });
  for (const failure of ["microphone", "server", "recorder", "setup"] as const) {
    it(`allows a fresh retry after ${failure} failure`, async () => {
      failMic = failure === "microphone";
      failRecorder = failure === "recorder";
      failSetup = failure === "setup";
      if (failure === "server") { response = deferred<Response>(); response.resolve(Response.json({ ok: false, error: "synthetic failure" }, { status: 503 })); }
      const stopSpy = failure === "server" ? mock.method(Track.prototype, "stop") : null;
      await startRecording();
      if (stopSpy) assert.equal(stopSpy.mock.calls.length, 1);
      assert.equal(flowStore.get().isRecording, false);
      assert.equal(flowStore.get().recStartDisabled, false);
      assert.ok(streams.every((s) => s.track.readyState === "ended"));
      failMic = false; failRecorder = false; failSetup = false; response = null;
      await startRecording();
      assert.equal(flowStore.get().isRecording, true);
    });
  }
  it("stops a late microphone without changing a fresh recording", async () => {
    const delayed = deferred<Stream>();
    const originalMic = navigator.mediaDevices.getUserMedia;
    mock.method(navigator.mediaDevices, "getUserMedia", () => delayed.promise);
    const old = startRecording();
    const duplicate = startRecording();
    await cancelRecording();
    mock.method(navigator.mediaDevices, "getUserMedia", originalMic);
    await startRecording();
    const sid = flowStore.get().recordingSid;
    const late = new Stream();
    delayed.resolve(late);
    await Promise.all([old, duplicate]);
    assert.equal(late.track.readyState, "ended");
    assert.equal(starts, 1);
    assert.equal(flowStore.get().recordingSid, sid);
    assert.equal(flowStore.get().isStarting, false);
  });
  it("ignores a cancelled start response after a fresh recording takes ownership", async () => {
    const delayed = deferred<Response>(); response = delayed;
    const old = startRecording();
    await untilStart();
    await cancelRecording();
    response = null;
    await startRecording();
    const sid = flowStore.get().recordingSid;
    delayed.resolve(Response.json({ ok: true, session_id: "synthetic-cancelled" }));
    await old;
    assert.equal(flowStore.get().recordingSid, sid);
    assert.equal(flowStore.get().stateText, "녹음 중");
    assert.equal(streams[0].track.readyState, "ended");
    assert.equal(streams[1].track.readyState, "live");
  });
});
