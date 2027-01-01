import { afterEach, beforeEach, test, mock } from "node:test";
import assert from "node:assert/strict";
import { wsOp, wsStore } from "./workspace-store.ts";

const initial = structuredClone(wsStore().get());
const windowDescriptor = Object.getOwnPropertyDescriptor(globalThis, "window");

const flush = async (rounds = 20) => {
  for (let i = 0; i < rounds; i++) await new Promise<void>((resolve) => setImmediate(resolve));
};

beforeEach(() => {
  wsStore().set(structuredClone(initial));
  Object.defineProperty(globalThis, "window", {
    configurable: true,
    value: { setTimeout: () => 0, clearTimeout: () => {}, setInterval: () => 0, clearInterval: () => {} },
  });
});

afterEach(() => {
  mock.restoreAll();
  wsStore().set(structuredClone(initial));
  if (windowDescriptor) Object.defineProperty(globalThis, "window", windowDescriptor);
  else Reflect.deleteProperty(globalThis, "window");
});

test("a delayed transcript request failure leaves the meeting the user moved to untouched", async () => {
  let release!: () => void;
  const gate = new Promise<void>((resolve) => { release = resolve; });
  mock.method(globalThis, "fetch", async () => {
    await gate;
    throw new Error("offline");
  });
  wsStore().set({ sid: "meeting-a" } as never);
  const pending = wsOp().onTranscriptDecision({});
  await flush();
  wsStore().set({ sid: "meeting-b", recoveryLine: "B-line", transcriptBusy: true } as never);
  release();
  await pending;
  const cur = wsStore().get();
  assert.equal(cur.recoveryLine, "B-line");
  assert.equal(cur.transcriptBusy, true);
});
