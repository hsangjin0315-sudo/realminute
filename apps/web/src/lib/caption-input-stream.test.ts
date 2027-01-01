import assert from "node:assert/strict";
import { setImmediate } from "node:timers/promises";
import { test, type TestContext } from "node:test";
import { createCaptionInput, type CaptionInputEvent } from "./caption-input.ts";

const RUN = "abcdef0123456789abcdef0123456789";
const FRAME_SAMPLES = 24000;

class Socket {
  static OPEN = 1;
  static opened: Socket[] = [];
  readyState = 0;
  sent: unknown[] = [];
  onopen: null | (() => void) = null;
  onmessage: null | ((event: { data: unknown }) => void) = null;
  onclose: null | (() => void) = null;
  onerror: null | (() => void) = null;
  constructor() { Socket.opened.push(this); }
  send(data: unknown) { this.sent.push(data); }
  close() { this.readyState = 3; }
  reply(value: object) { this.onmessage?.({ data: JSON.stringify(value) }); }
  drop() { this.readyState = 3; this.onclose?.(); }
  frames() {
    return this.sent.filter(data => data instanceof ArrayBuffer)
      .map(data => new DataView(data as ArrayBuffer).getUint32(4) / FRAME_SAMPLES);
  }
  async bind(lastSeq: number | null) {
    this.readyState = Socket.OPEN;
    this.onopen?.();
    assert.equal(this.sent.at(-1), JSON.stringify({ t: "caption.bind", sid: "meeting-a", run: RUN }));
    this.reply({ t: "caption.bound", sample_rate: 48000, last_seq: lastSeq });
    await setImmediate();
  }
}

function streaming(t: TestContext, onChange?: (event: CaptionInputEvent) => void) {
  let now = 0;
  const originals = new Map<string, PropertyDescriptor | undefined>();
  const set = (key: string, value: unknown) => {
    originals.set(key, Object.getOwnPropertyDescriptor(globalThis, key));
    Object.defineProperty(globalThis, key, { configurable: true, writable: true, value });
  };
  const ports: Array<{ onmessage: null | ((event: { data: unknown }) => void) }> = [];
  class Worklet {
    port = { onmessage: null as null | ((event: { data: unknown }) => void), postMessage() {}, close() {} };
    connect() {}
    disconnect() {}
    constructor() { ports.push(this.port); }
  }
  Socket.opened = [];
  const httpFrames: string[] = [];
  set("window", new EventTarget());
  set("location", new URL("http://localhost/"));
  set("performance", { now: () => now });
  set("WebSocket", Socket);
  set("AudioWorkletNode", Worklet);
  set("AudioContext", class {
    state = "running";
    sampleRate = 48000;
    audioWorklet = { addModule: async () => {} };
    resume() { return Promise.resolve(); }
    close() { return Promise.resolve(); }
    createMediaStreamSource() { return { connect() {}, disconnect() {} }; }
  });
  set("fetch", (path: string) => {
    const request = new URL(path, "http://localhost").pathname.split("/").at(-1)!;
    if (request === "frame") httpFrames.push(path);
    return Promise.resolve(request === "open"
      ? Response.json({ ok: true, run: RUN, sample_rate: 48000, pcm_stream: true })
      : Response.json({ ok: true }));
  });
  const input = createCaptionInput({ enabled: true, onChange });
  t.after(async () => {
    input.close();
    await setImmediate();
    for (const [key, descriptor] of originals) {
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else Reflect.deleteProperty(globalThis, key);
    }
  });
  return {
    input, httpFrames,
    frame(sequence: number) {
      const pcm = new Int16Array(FRAME_SAMPLES);
      ports.at(-1)?.onmessage?.({ data: { sequence, offset: sequence * FRAME_SAMPLES, buffer: pcm.buffer } });
    },
    elapse(ms: number) { now += ms; },
    async reconnect() {
      const count = Socket.opened.length;
      Socket.opened.at(-1)!.drop();
      for (let i = 0; i < 100 && Socket.opened.length === count; i++) await new Promise(resolve => setTimeout(resolve, 10));
      assert.equal(Socket.opened.length, count + 1);
      return Socket.opened.at(-1)!;
    },
  };
}

test("a reconnected PCM stream skips audio too old to caption live and resends recent audio", async t => {
  const h = streaming(t);
  h.input.update({ kind: "recording", stream: {} as MediaStream, sid: "meeting-a" });
  for (let i = 0; i < 5 && !Socket.opened.length; i++) await setImmediate();
  const first = Socket.opened[0];
  await first.bind(null);
  h.frame(0);
  h.elapse(500);
  h.frame(1);
  h.elapse(500);
  h.frame(2);
  assert.deepEqual(first.frames(), [0, 1, 2]);
  first.reply({ t: "caption.ack", seq: 0, ok: true });
  first.reply({ t: "caption.ack", seq: 1, ok: true });

  const brief = await h.reconnect();
  h.elapse(100);
  await brief.bind(1);
  assert.deepEqual(brief.frames(), [2]);
  h.frame(3);
  assert.deepEqual(brief.frames(), [2, 3]);
  brief.reply({ t: "caption.ack", seq: 2, ok: true });

  const long = await h.reconnect();
  for (const sequence of [4, 5, 6]) {
    h.elapse(500);
    h.frame(sequence);
  }
  h.elapse(100);
  await long.bind(2);
  assert.deepEqual(long.frames(), [6]);
  h.elapse(500);
  h.frame(7);
  assert.deepEqual(long.frames(), [6, 7]);
  assert.deepEqual(h.httpFrames, []);
});

test("a reconnected PCM stream stays in retrying until audio is acknowledged", async t => {
  const retrying: boolean[] = [];
  const h = streaming(t, event => { if (event.kind === "transport") retrying.push(event.retrying); });
  h.input.update({ kind: "recording", stream: {} as MediaStream, sid: "meeting-a" });
  for (let i = 0; i < 5 && !Socket.opened.length; i++) await setImmediate();
  await Socket.opened[0].bind(null);
  h.frame(0);

  const next = await h.reconnect();
  await next.bind(null);
  assert.deepEqual(retrying, [true]);
  next.reply({ t: "caption.ack", seq: 0, ok: true });
  assert.deepEqual(retrying, [true, false]);
});

test("a PCM stream that reopens its run reports a later loss again", async t => {
  const retrying: boolean[] = [];
  const h = streaming(t, event => { if (event.kind === "transport") retrying.push(event.retrying); });
  h.input.update({ kind: "recording", stream: {} as MediaStream, sid: "meeting-a", noteRevision: "note-1" });
  for (let i = 0; i < 5 && !Socket.opened.length; i++) await setImmediate();
  await Socket.opened[0].bind(null);
  h.frame(0);

  const expired = await h.reconnect();
  expired.readyState = Socket.OPEN;
  expired.onopen?.();
  expired.reply({ t: "caption.bound", block: "caption-unknown-run" });
  for (let i = 0; i < 5 && Socket.opened.length < 3; i++) await setImmediate();
  await Socket.opened[2].bind(null);
  await h.reconnect();
  assert.deepEqual(retrying, [true, true]);
});
