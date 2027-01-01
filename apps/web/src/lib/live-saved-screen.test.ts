import { test } from "node:test";
import assert from "node:assert/strict";
import { config } from "./config.ts";
import { session } from "./csrf.ts";

class FakeSocket {
  static OPEN = 1;
  static CONNECTING = 0;
  static last: FakeSocket;
  readyState = 1;
  onopen?: () => void;
  onmessage?: (event: { data: string }) => void;
  onclose?: () => void;
  constructor() { FakeSocket.last = this; }
  send() {}
  close() {}
}
const quiet = { addEventListener: () => {}, setTimeout, clearTimeout };
Object.defineProperty(globalThis, "window", { configurable: true, value: quiet });
Object.defineProperty(globalThis, "document", { configurable: true, value: quiet });
Object.defineProperty(globalThis, "location", { configurable: true, value: { protocol: "https:", host: "meetings.example" } });
Object.defineProperty(globalThis, "localStorage", { configurable: true, value: { getItem: () => null, setItem: () => {}, removeItem: () => {} } });
Object.defineProperty(globalThis, "WebSocket", { configurable: true, value: FakeSocket });

test("the screen saved on the device says when the server answers again, with and without sign-in", async () => {
  config.deviceOffline = true;
  for (const userId of ["", "local:a"]) {
    session().userId = userId;
    const url = `./live.ts?user=${userId}`;
    const live: typeof import("./live.ts") = await import(url);
    live.startLive();
    assert.equal(live.liveStore.get().backAfterOffline, false);
    FakeSocket.last.onopen?.();
    if (userId) FakeSocket.last.onmessage?.({ data: JSON.stringify({ t: "hello", me: { id: userId } }) });
    assert.equal(live.liveStore.get().backAfterOffline, true, userId || "no sign-in");
  }
});
