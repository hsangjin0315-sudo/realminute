import assert from "node:assert/strict";
import test from "node:test";
import { renderHook } from "./lib/hook-render.ts";
import { flowStore } from "./features/new/flow-store.ts";

test("the tab title follows recording state without re-rendering its parent", async () => {
  const doc = { title: "Base" };
  Object.defineProperty(globalThis, "document", { configurable: true, value: doc });
  const { StatusTitle } = await import("./status-title.ts");
  const parent = renderHook(() => {
    StatusTitle();
    return "parent";
  }, undefined);
  assert.equal(doc.title, "Base");
  flowStore.set({ isRecording: true, recordingSid: "demo-title-890", elapsedSec: 65 });
  assert.match(doc.title, /녹음 중/);
  flowStore.set({ isRecording: false, recordingSid: null, elapsedSec: 0, jobActive: false, stage: "" });
  assert.equal(doc.title, "Base");
  parent.unmount();
  Reflect.deleteProperty(globalThis, "document");
});
