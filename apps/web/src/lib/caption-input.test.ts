import assert from "node:assert/strict";
import { setImmediate } from "node:timers/promises";
import { test, type TestContext } from "node:test";
import { createCaptionInput } from "./caption-input.ts";
import type { CaptionInputEvent } from "./caption-input.ts";

const RUN = "abcdef0123456789abcdef0123456789";

function harness(t: TestContext) {
  let now = 0;
  const originals = new Map<string, PropertyDescriptor | undefined>();
  const set = (key: string, value: unknown) => {
    originals.set(key, Object.getOwnPropertyDescriptor(globalThis, key));
    Object.defineProperty(globalThis, key, { configurable: true, writable: true, value });
  };
  let closed = 0;
  const worklets: Worklet[] = [];
  class Worklet {
    port = {
      onmessage: null as null | ((event: { data: unknown }) => void),
      postMessage() {},
      close() {},
    };
    connect() {}
    disconnect() {}
    constructor() { worklets.push(this); }
  }
  const window = new EventTarget();
  set("window", window);
  set("performance", { now: () => now });
  set("AudioWorkletNode", Worklet);
  set("AudioContext", class {
    state = "running";
    sampleRate = 48000;
    audioWorklet = { addModule: async () => {} };
    resume() { return Promise.resolve(); }
    close() { closed++; return Promise.resolve(); }
    createMediaStreamSource() { return { connect() {}, disconnect() {} }; }
  });
  const requests: string[] = [];
  const frames: Array<{ sid: string | null; sequence: number; offset: number; first: number }> = [];
  const opens: Array<(accepted: boolean) => void> = [];
  set("fetch", (path: string, init: RequestInit) => {
    const url = new URL(path, "http://localhost");
    const request = url.pathname.split("/").at(-1)!;
    requests.push(request);
    if (request === "open") {
      return new Promise<Response>(resolve => {
        opens.push(accepted => resolve(accepted
          ? Response.json({ ok: true, run: RUN, sample_rate: 48000 })
          : Response.json({ ok: false }, { status: 403 })));
      });
    }
    if (request === "frame") {
      frames.push({
        sid: url.searchParams.get("session_id"),
        sequence: Number(url.searchParams.get("seq")),
        offset: Number(url.searchParams.get("sample_offset")),
        first: new Int16Array(init.body as ArrayBuffer)[0],
      });
    }
    return Promise.resolve(Response.json({ ok: true }));
  });
  const input = createCaptionInput(true);
  t.after(async () => {
    input.close();
    for (const complete of opens.splice(0)) complete(false);
    await setImmediate();
    for (const [key, descriptor] of originals) {
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else Reflect.deleteProperty(globalThis, key);
    }
  });
  return {
    input, requests, frames, opens,
    stream: {} as MediaStream,
    closed: () => closed,
    frame(sequence: number, capture = worklets.at(-1)) {
      assert.ok(capture);
      const pcm = new Int16Array(24000);
      pcm[0] = sequence + 100;
      capture.port.onmessage?.({ data: { sequence, offset: sequence * pcm.length, buffer: pcm.buffer } });
    },
    elapse(ms: number) { now += ms; },
  };
}

test("preparing retains ordered PCM through matching binding and open approval", async t => {
  const h = harness(t);
  h.input.update({ kind: "preparing", stream: h.stream, expectedSid: "meeting-a" });
  await setImmediate();
  h.frame(0);
  h.frame(1);
  assert.deepEqual(h.requests, []);
  h.input.update({ kind: "recording", stream: h.stream, sid: "meeting-a" });
  await setImmediate();
  h.frame(2);
  assert.deepEqual(h.requests, ["open"]);
  h.opens.shift()!(true);
  await setImmediate();
  assert.deepEqual(h.frames, [0, 1, 2].map(sequence => ({
    sid: "meeting-a", sequence, offset: sequence * 24000, first: sequence + 100,
  })));
});

test("startup PCM is limited by both age and frame count", async t => {
  const h = harness(t);
  h.input.update({ kind: "preparing", stream: h.stream, expectedSid: null });
  await setImmediate();
  for (let sequence = 0; sequence < 25; sequence++) h.frame(sequence);
  h.input.update({ kind: "recording", stream: h.stream, sid: "meeting-a" });
  await setImmediate();
  h.opens.shift()!(true);
  await setImmediate();
  assert.deepEqual(h.frames.map(frame => frame.sequence), Array.from({ length: 20 }, (_, i) => i + 5));
  h.input.update({ kind: "paused" });
  h.input.update({ kind: "preparing", stream: h.stream, expectedSid: null });
  await setImmediate();
  h.frame(0);
  h.elapse(10_001);
  h.frame(1);
  h.input.update({ kind: "recording", stream: h.stream, sid: "meeting-a" });
  await setImmediate();
  h.opens.shift()!(true);
  await setImmediate();
  assert.equal(h.frames.length, 21);
  assert.equal(h.frames.at(-1)?.sequence, 1);
});

test("changing the meeting or stream discards previously prepared PCM", async t => {
  const h = harness(t);
  for (const replacement of [
    { stream: h.stream, sid: "meeting-b" },
    { stream: {} as MediaStream, sid: "meeting-a" },
  ]) {
    const before = h.frames.length;
    h.input.update({ kind: "preparing", stream: h.stream, expectedSid: "meeting-a" });
    await setImmediate();
    h.frame(9);
    h.input.update({ kind: "recording", ...replacement });
    await setImmediate();
    h.opens.shift()!(true);
    await setImmediate();
    assert.equal(h.frames.length, before);
    h.frame(0);
    await setImmediate();
    assert.equal(h.frames.at(-1)?.sequence, 0);
    h.input.update({ kind: "paused" });
  }
  assert.equal(h.closed(), 4);
});

test("a refused or stopped admission discards prepared PCM and a late run closes", async t => {
  const h = harness(t);
  for (const acceptedAfterStop of [false, true]) {
    h.input.update({ kind: "preparing", stream: h.stream, expectedSid: "meeting-a" });
    await setImmediate();
    h.frame(0);
    h.input.update({ kind: "recording", stream: h.stream, sid: "meeting-a" });
    await setImmediate();
    if (acceptedAfterStop) h.input.close();
    h.opens.shift()!(acceptedAfterStop);
    await setImmediate();
    assert.equal(h.frames.length, 0);
    h.input.update({ kind: "paused" });
  }
  assert.deepEqual(h.requests, ["open", "open", "close"]);
  assert.equal(h.closed(), 2);
});

test("a preparing update after a failed capture for the same stream opens no run", async t => {
  const h = harness(t);
  const Context = globalThis.AudioContext;
  let denied = 0;
  globalThis.AudioContext = new Proxy(Context, {
    construct(target, args) {
      if (denied++ === 0) throw new Error("denied");
      return Reflect.construct(target, args);
    },
  });
  h.input.update({ kind: "recording", stream: h.stream, sid: "meeting-a" });
  h.input.update({ kind: "preparing", stream: h.stream, expectedSid: "meeting-a" });
  h.input.update({ kind: "recording", stream: h.stream, sid: "meeting-a" });
  await setImmediate();
  assert.equal(denied, 1);
  assert.deepEqual(h.requests, []);
});

test("pausing after a failed capture reports the pause for the same meeting", async t => {
  const h = harness(t);
  globalThis.AudioContext = class { constructor() { throw new Error("denied"); } } as unknown as typeof AudioContext;
  const events: CaptionInputEvent[] = [];
  const input = createCaptionInput({ enabled: true, onChange: event => events.push(event) });
  input.update({ kind: "recording", stream: h.stream, sid: "meeting-a" });
  input.update({ kind: "paused" });
  input.close();
  assert.deepEqual(events.map(event => event.kind === "empty" ? [event.sid, event.reason] : event.kind), [
    ["meeting-a", "unavailable"], ["meeting-a", "paused"], [null, "closed"],
  ]);
  assert.equal(new Set(events.map(event => event.kind === "empty" && event.generation)).size, 1);
});

test("pausing before binding leaves the resumed run without startup PCM", async t => {
  const h = harness(t);
  h.input.update({ kind: "preparing", stream: h.stream, expectedSid: "meeting-a" });
  await setImmediate();
  h.frame(9);
  h.input.update({ kind: "paused" });
  assert.deepEqual(h.requests, []);
  h.input.update({ kind: "recording", stream: h.stream, sid: "meeting-a" });
  await setImmediate();
  h.opens.shift()!(true);
  await setImmediate();
  assert.equal(h.frames.length, 0);
  h.frame(0);
  await setImmediate();
  assert.deepEqual(h.frames.map(frame => frame.sequence), [0]);
});
