import assert from "node:assert/strict";
import test from "node:test";
import { renderHook } from "../../lib/hook-render.ts";
import { useDevice, useDockJoin } from "./device-hooks.ts";
import { flowStore } from "./flow-store.ts";

test("recording timer ticks do not re-render device readers", () => {
  const device = renderHook(() => useDevice(), undefined);
  const join = renderHook(() => useDockJoin(), undefined);
  const deviceRenders = device.renders;
  const joinRenders = join.renders;
  flowStore.set({ elapsedSec: flowStore.get().elapsedSec + 1 });
  flowStore.set({ elapsedSec: flowStore.get().elapsedSec + 1 });
  assert.equal(device.renders, deviceRenders);
  assert.equal(join.renders, joinRenders);
  device.unmount();
  join.unmount();
});

test("recording start reaches device readers", () => {
  const device = renderHook(() => useDevice(), undefined);
  const at = (): string => device.current.at;
  const before = device.renders;
  assert.equal(at(), "none");
  flowStore.set({ isRecording: true, recordingSid: "demo-device-890" });
  assert.equal(device.renders, before + 1);
  assert.equal(at(), "meeting");
  flowStore.set({ isRecording: false, recordingSid: null });
  assert.equal(at(), "none");
  device.unmount();
});
