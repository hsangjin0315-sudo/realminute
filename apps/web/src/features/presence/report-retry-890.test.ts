import assert from "node:assert/strict";
import test from "node:test";
import { liveStore, startLive } from "../../lib/live.ts";
import { flowStore } from "../new/flow-store.ts";
import { pastStore } from "../past/past-store.ts";
import { startPresence } from "./report.ts";

test("connected presence follows meeting changes after coalescing and retries unsent reports", async (t) => {
  const keys = ["window", "document", "Element", "WebSocket", "location"] as const;
  const original = keys.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));
  const initialPast = pastStore.get();
  const initialFlow = flowStore.get();
  const initialLive = liveStore.get();
  const timers = new Map<number, { fn: () => void; delay: number }>();
  const windowListeners = new Map<string, () => void>();
  const documentListeners = new Map<string, Array<(ev: Event) => void>>();
  const sent: Array<{ t: string; sid: string; field: string }> = [];
  const sockets: Socket[] = [];
  let nextTimer = 0;

  class Socket {
    static OPEN = 1;
    static CONNECTING = 0;
    readyState = Socket.OPEN;
    onopen: (() => void) | null = null;
    onmessage: ((event: { data: string }) => void) | null = null;
    onclose: (() => void) | null = null;
    constructor() { sockets.push(this); }
    send(data: string) { sent.push(JSON.parse(data)); }
  }

  t.after(() => {
    pastStore.set(initialPast);
    flowStore.set(initialFlow);
    liveStore.set(initialLive);
    timers.clear();
    keys.forEach((key, index) => {
      const descriptor = original[index];
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else Reflect.deleteProperty(globalThis, key);
    });
  });
  Object.defineProperty(globalThis, "window", { configurable: true, value: {
    setTimeout: (fn: () => void, delay = 0) => {
      const id = ++nextTimer;
      timers.set(id, { fn, delay });
      return id;
    },
    clearTimeout: (id: number) => { timers.delete(id); },
    addEventListener: (type: string, fn: () => void) => { windowListeners.set(type, fn); },
  } });
  Object.defineProperty(globalThis, "document", { configurable: true, value: {
    activeElement: null,
    addEventListener: (type: string, fn: (ev: Event) => void) => {
      documentListeners.set(type, [...(documentListeners.get(type) ?? []), fn]);
    },
  } });
  Object.defineProperty(globalThis, "Element", { configurable: true, value: class {} });
  Object.defineProperty(globalThis, "WebSocket", { configurable: true, value: Socket });
  Object.defineProperty(globalThis, "location", { configurable: true, value: {
    protocol: "https:", host: "meetings.example", pathname: "/meetings",
  } });

  const pending = () => [...timers.values()].filter((timer) => timer.delay === 0).length;
  const drain = () => {
    for (const [id, timer] of timers) {
      if (timer.delay !== 0) continue;
      timers.delete(id);
      timer.fn();
    }
  };
  const hello = (socket: Socket) => {
    socket.onopen!();
    socket.onmessage!({ data: JSON.stringify({ t: "hello", sessions: [] }) });
  };
  const focus = (sid: string) => ({ t: "focus", sid, field: "" });

  pastStore.set({ viewSid: "demo-presence-a" });
  startPresence();
  startPresence();
  startLive();
  assert.equal(sockets.length, 1);
  hello(sockets[0]);
  drain();
  assert.deepEqual(sent, [focus("demo-presence-a")]);
  sent.length = 0;

  await t.test("B then A before the callback does not suppress a later B transition", () => {
    pastStore.set({ viewSid: "demo-presence-b" });
    pastStore.set({ viewSid: "demo-presence-a" });
    assert.equal(pending(), 1);
    drain();
    assert.deepEqual(sent, []);
    assert.equal(pending(), 0);

    pastStore.set({ viewSid: "demo-presence-b" });
    assert.equal(pending(), 1);
    drain();
    assert.deepEqual(sent, [focus("demo-presence-b")]);
    sent.length = 0;
  });

  await t.test("pending changes coalesce and unrelated ticks remain silent", () => {
    pastStore.set({ viewSid: "demo-presence-c" });
    pastStore.set({ viewSid: "demo-presence-d" });
    flowStore.set({ elapsedSec: 21 });
    assert.equal(pending(), 1);
    drain();
    assert.deepEqual(sent, [focus("demo-presence-d")]);
    sent.length = 0;

    flowStore.set({ elapsedSec: 22 });
    flowStore.set({ elapsedSec: 23 });
    assert.equal(pending(), 0);
    assert.deepEqual(sent, []);
  });

  await t.test("focus retries a failed send without repeatedly scheduling idle ticks", () => {
    sockets[0].readyState = Socket.CONNECTING;
    pastStore.set({ viewSid: "demo-presence-e" });
    drain();
    assert.deepEqual(sent, []);
    flowStore.set({ elapsedSec: 24 });
    assert.equal(pending(), 0);

    sockets[0].readyState = Socket.OPEN;
    for (const listener of documentListeners.get("focusin") ?? []) listener({ target: null } as Event);
    assert.equal(pending(), 1);
    drain();
    assert.deepEqual(sent, [focus("demo-presence-e")]);
    sent.length = 0;
  });

  await t.test("reconnection reports the same meeting even after an unsent callback", () => {
    sockets[0].readyState = 3;
    sockets[0].onclose!();
    assert.equal(pending(), 0);
    pastStore.set({ viewSid: "demo-presence-f" });
    assert.equal(pending(), 1);
    drain();
    assert.deepEqual(sent, []);

    windowListeners.get("online")!();
    assert.equal(sockets.length, 2);
    hello(sockets[1]);
    assert.equal(pending(), 1);
    drain();
    assert.deepEqual(sent, [focus("demo-presence-f")]);
    assert.equal(timers.size, 0);
  });
});
