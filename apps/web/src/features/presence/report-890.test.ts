import assert from "node:assert/strict";
import test from "node:test";
import { startPresence } from "./report.ts";
import { flowStore } from "../new/flow-store.ts";
import { pastStore } from "../past/past-store.ts";

test("unrelated store ticks do not schedule presence reports", () => {
  const timeouts: Array<() => void> = [];
  const listeners: Record<string, Array<() => void>> = {};
  Object.defineProperty(globalThis, "window", {
    configurable: true,
    value: {
      setTimeout: (fn: () => void) => {
        timeouts.push(fn);
        return timeouts.length;
      },
      clearTimeout: () => {},
      addEventListener: () => {},
    },
  });
  Object.defineProperty(globalThis, "document", {
    configurable: true,
    value: {
      activeElement: null,
      addEventListener: (type: string, fn: () => void) => {
        (listeners[type] ??= []).push(fn);
      },
    },
  });
  Object.defineProperty(globalThis, "Element", { configurable: true, value: class {} });
  startPresence();
  const runAll = () => {
    while (timeouts.length) timeouts.shift()!();
  };
  flowStore.set({ elapsedSec: 11 });
  assert.equal(timeouts.length, 1);
  runAll();
  flowStore.set({ elapsedSec: 12 });
  flowStore.set({ elapsedSec: 13 });
  assert.equal(timeouts.length, 0);
  pastStore.set({ viewSid: "demo-presence-890" });
  assert.equal(timeouts.length, 1);
  runAll();
  pastStore.set({ viewSid: null });
  assert.equal(timeouts.length, 1);
  runAll();
  assert.equal(typeof listeners.focusin?.[0], "function");
  listeners.focusin[0]();
  assert.equal(timeouts.length, 1);
  runAll();
});
