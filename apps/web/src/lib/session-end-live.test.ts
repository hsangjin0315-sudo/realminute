import assert from "node:assert/strict";
import { it, mock } from "node:test";
import { onLive, startLive } from "./live.ts";

it("reports an ended sign-in when the lost live socket is answered with 401", async () => {
  const globals = globalThis as unknown as Record<string, unknown>;
  const timers: (() => unknown)[] = [];
  const seen: string[] = [];
  class Socket {
    static OPEN = 1;
    static CONNECTING = 0;
    static last: Socket;
    readyState = 0;
    onopen = () => {};
    onclose = () => {};
    constructor() { Socket.last = this; }
  }
  Object.defineProperty(globalThis, "navigator", { configurable: true, value: { onLine: true } });
  globals.window = { setTimeout: (fn: () => unknown) => timers.push(fn), clearTimeout: () => {}, addEventListener: () => {} };
  globals.document = { addEventListener: () => {} };
  globals.location = { protocol: "http:", host: "localhost" };
  globals.WebSocket = Socket;
  mock.method(globalThis, "fetch", async () => new Response("", { status: 401 }));
  const off = onLive((message) => seen.push(message.t));
  try {
    startLive();
    Socket.last.readyState = 3;
    Socket.last.onclose();
    await timers[0]();
    assert.deepEqual(seen, ["closed", "signed-out"]);
  } finally {
    off();
    mock.restoreAll();
  }
});
