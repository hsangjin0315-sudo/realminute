import { afterEach, beforeEach, describe, it } from "node:test";
import assert from "node:assert/strict";
import { reg } from "../../registry.ts";
import { pastStore } from "../past/past-store.ts";
import { openLanding, openLocal } from "../past/past-store.ts";
import { flowStore } from "./flow-store.ts";
import { attachStore, startRecording } from "./flow.ts";
import { cancelRecording } from "./flow.ts";

const initialFlow = structuredClone(flowStore.get());
const initialPast = structuredClone(pastStore.get());
const originalReg = { ...reg };
const globals = ["window", "navigator", "document", "localStorage", "MediaRecorder"] as const;
const descriptors = globals.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));

describe("record start keeps focus when the microphone is missing (#864)", () => {
  let focused = 0;
  beforeEach(() => {
    flowStore.set(initialFlow);
    pastStore.set(structuredClone(initialPast));
    Object.assign(reg, originalReg);
    attachStore.set({ items: [] });
    focused = 0;
    const body = {};
    const startBtn = { disabled: false, focus() { focused += 1; } };
    const storage = new Map<string, string>();
    Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
      getItem: (key: string) => storage.get(key) ?? null,
      setItem: (key: string, value: string) => storage.set(key, value),
      removeItem: (key: string) => storage.delete(key),
    } });
    Object.defineProperty(globalThis, "window", { configurable: true, value: {
      setTimeout: (fn: () => void) => setTimeout(fn, 0), clearTimeout,
      setInterval: () => 0, clearInterval, confirm: () => true,
    } });
    Object.defineProperty(globalThis, "navigator", { configurable: true, value: {
      onLine: true,
      mediaDevices: { getUserMedia: async () => { throw Object.assign(new Error("Requested device not found"), { name: "NotFoundError" }); } },
    } });
    Object.defineProperty(globalThis, "document", { configurable: true, value: {
      body,
      activeElement: body,
      querySelector: (sel: string) => (sel === "[data-record-start]" ? startBtn : null),
    } });
    reg.past = {
      ...reg.past, refreshSessions: async () => {}, openDetail: async () => {},
      openLocal: async () => {},
    };
    reg.wsPast = {
      sid: () => null, bind: () => {}, reveal: () => {}, hide: () => {}, onStageChange: () => {},
      refreshChat: async () => {}, refreshDoc: async () => {}, refreshWikiStatus: async () => {},
    } as never;
  });

  afterEach(() => {
    Object.assign(reg, originalReg);
    globals.forEach((key, index) => {
      const descriptor = descriptors[index];
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else Reflect.deleteProperty(globalThis, key);
    });
  });

  it("returns focus to the record-start button after the mic error", async () => {
    await startRecording();
    assert.equal(flowStore.get().mode, "error");
    assert.match(flowStore.get().stateText, /마이크를 찾지 못했습니다/);
    assert.ok(focused > 0, "the still-present start button takes focus back");
  });

  it("leaves focus alone when the user already moved it elsewhere", async () => {
    const elsewhere = {};
    Object.defineProperty(globalThis, "document", { configurable: true, value: {
      ...(globalThis.document as object),
      activeElement: elsewhere,
    } });
    await startRecording();
    assert.equal(focused, 0, "a user's own focus target is never yanked back");
  });

  function controlFocus() {
    const timers: Array<() => void> = [];
    let target = { disabled: true, focus() { focused += 1; } };
    Object.assign(window, { setTimeout: (fn: () => void) => { timers.push(fn); return timers.length; } });
    Object.assign(document, { querySelector: (selector: string) => selector === "[data-record-start]" ? target : null });
    return {
      timers,
      enable() { target.disabled = false; },
      replace() { target = { disabled: false, focus() { focused += 1; } }; },
      drain() { for (const run of timers.splice(0)) run(); },
    };
  }

  for (const view of ["landing", "local", "round trip"] as const) {
    it(`cancels a pending record-start repair after opening ${view} while focus stays on BODY`, async () => {
      const focus = controlFocus();
      pastStore.set({ viewSid: "s1", localView: false });
      await startRecording();
      assert.equal(focus.timers.length, 1);
      if (view === "local") await openLocal();
      else openLanding();
      if (view === "round trip") pastStore.set({ viewSid: "s1", localView: false });
      focus.replace();
      assert.equal(document.activeElement, document.body);
      focus.drain();
      assert.equal(focused, 0);
      assert.equal(focus.timers.length, 0);
    });
  }

  it("repairs the record-start button once enabled in the originating view", async () => {
    const focus = controlFocus();
    await startRecording();
    assert.equal(focus.timers.length, 1);
    focus.enable();
    focus.drain();
    assert.equal(focused, 1);
    assert.equal(focus.timers.length, 0);
  });

  it("a new recording attempt cancels the old repair without losing its own repair", async () => {
    const focus = controlFocus();
    await startRecording();
    assert.equal(focus.timers.length, 1);
    let rejectMic!: (error: Error) => void;
    let requested!: () => void;
    const pending = new Promise<void>((resolve) => { requested = resolve; });
    Object.assign(navigator.mediaDevices, { getUserMedia: () => {
      requested();
      return new Promise<MediaStream>((_resolve, reject) => { rejectMic = reject; });
    } });
    const retry = startRecording();
    await pending;
    try {
      await startRecording();
      focus.replace();
      assert.equal(document.activeElement, document.body);
      focus.drain();
      assert.equal(focused, 0);
      assert.equal(focus.timers.length, 0);
    } finally {
      rejectMic(Object.assign(new Error("Requested device not found"), { name: "NotFoundError" }));
      await retry;
    }
    assert.equal(focused, 1);
    assert.match(flowStore.get().stateText, /마이크를 찾지 못했습니다/);
  });

  it("cancelling a recording action stops its pending focus repair", async () => {
    const focus = controlFocus();
    await startRecording();
    assert.equal(focus.timers.length, 1);
    await cancelRecording();
    focus.replace();
    focus.drain();
    assert.equal(focused, 0);
    assert.equal(focus.timers.length, 0);
  });

  it("does not schedule a repair when the view changes before the mic failure", async () => {
    const focus = controlFocus();
    let rejectMic!: (error: Error) => void;
    let requested!: () => void;
    const pending = new Promise<void>((resolve) => { requested = resolve; });
    Object.assign(navigator.mediaDevices, { getUserMedia: () => {
      requested();
      return new Promise<MediaStream>((_resolve, reject) => { rejectMic = reject; });
    } });
    const recording = startRecording();
    await pending;
    try {
      await openLocal();
      focus.replace();
    } finally {
      rejectMic(Object.assign(new Error("Requested device not found"), { name: "NotFoundError" }));
      await recording;
    }
    assert.equal(document.activeElement, document.body);
    assert.equal(focused, 0);
    assert.equal(focus.timers.length, 0);
  });
});
