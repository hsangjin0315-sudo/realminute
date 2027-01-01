// A retired socket cannot deliver lifecycle callbacks into its replacement (#322).
import assert from "node:assert/strict";
import { it } from "node:test";
import { liveStore, onLive, startLive } from "./live.ts";

it("ignores retired open/message/close callbacks after reconnect", () => {
  const globals = globalThis as unknown as Record<string, unknown>;
  const saved = new Map<string, PropertyDescriptor | undefined>(
    ["window", "document", "location", "WebSocket"].map((key) => [key, Object.getOwnPropertyDescriptor(globalThis, key)]),
  );
  const callbacks: (() => void)[] = [];
  const seen: Record<string, any>[] = [];
  const initial = structuredClone(liveStore.get());
  class Socket {
    static OPEN = 1;
    static CONNECTING = 0;
    static instances: Socket[] = [];
    readyState = 0;
    onopen = () => {};
    onclose = () => {};
    onmessage = (_event: { data: string }) => {};
    constructor(_url: string) { Socket.instances.push(this); }
    send(_message: string): void {}
  }
  const off = onLive((message) => seen.push(message));
  try {
    globals.window = {
      setTimeout: (callback: () => void) => { callbacks.push(callback); return callbacks.length; },
      clearTimeout: () => {}, addEventListener: () => {},
    };
    globals.document = { addEventListener: () => {} };
    globals.location = { protocol: "http:", host: "localhost" };
    globals.WebSocket = Socket;
    startLive();
    const old = Socket.instances[0];
    old.readyState = Socket.OPEN;
    old.onopen();
    old.readyState = 3;
    old.onclose();
    // close schedules its health probe followed by its reconnect callback.
    const retry = callbacks.at(-1)!;
    retry();
    const current = Socket.instances[1];
    current.readyState = Socket.OPEN;
    current.onopen();
    current.onmessage({ data: JSON.stringify({ t: "hello", me: { name: "Demo current" }, sessions: [] }) });
    const delivered = seen.length;
    old.onopen();
    old.onmessage({ data: JSON.stringify({ t: "hello", me: { name: "Demo retired" }, sessions: [] }) });
    old.onmessage({ data: JSON.stringify({ t: "edit.reset", sid: "demo-reset" }) });
    old.onclose();
    assert.equal(seen.length, delivered);
    assert.equal(liveStore.get().me?.name, "Demo current");
    assert.equal(liveStore.get().link, "up");
  } finally {
    off();
    liveStore.set(initial);
    for (const [key, descriptor] of saved) {
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else delete globals[key];
    }
  }
});
