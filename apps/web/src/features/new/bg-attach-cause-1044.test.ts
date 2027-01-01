import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { reg } from "../../registry.ts";
import { flowStore } from "./flow-store.ts";
import {
  attachStore,
  onAttachmentsChosen,
  requestMinutes,
} from "./flow.ts";
import {
  deviceNotices,
  noticeView,
} from "./device-notices.ts";

const REASON = "지원하지 않는 형식입니다";
const initialFlow = structuredClone(flowStore.get());
const originalReg = { ...reg };
const globals = ["window", "navigator", "localStorage"] as const;
const descriptors = globals.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));

describe("background attachment failure keeps the server reason", () => {
  beforeEach(() => {
    flowStore.set(structuredClone(initialFlow));
    flowStore.set({ recordingSid: "demo-bg-1" });
    deviceNotices.set({ items: {} });
    attachStore.set({ items: [] });
    Object.assign(reg, originalReg);
    reg.past = { ...reg.past, refreshSessions: async () => {}, openDetail: async () => {} };
    const storage = new Map<string, string>();
    Object.defineProperty(globalThis, "localStorage", {
      configurable: true,
      value: {
        getItem: (key: string) => storage.get(key) ?? null,
        setItem: (key: string, value: string) => storage.set(key, value),
        removeItem: (key: string) => storage.delete(key),
      },
    });
    Object.defineProperty(globalThis, "window", {
      configurable: true,
      value: {
        setTimeout: (fn: () => void) => setTimeout(fn, 0),
        clearTimeout,
        setInterval: () => 0,
        clearInterval,
      },
    });
    Object.defineProperty(globalThis, "navigator", {
      configurable: true,
      value: { onLine: true, locks: undefined },
    });
    mock.method(globalThis, "fetch", async (url: string) => {
      const path = new URL(url, "http://localhost").pathname;
      if (path.endsWith("/attachment")) {
        return Response.json({ ok: false, error: REASON }, { status: 400 });
      }
      return Response.json({ ok: true });
    });
  });

  afterEach(() => {
    mock.restoreAll();
    Object.assign(reg, originalReg);
    globals.forEach((key, index) => {
      const descriptor = descriptors[index];
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else Reflect.deleteProperty(globalThis, key);
    });
  });

  it("background notice keeps the file name, the server reason, and the next step", async () => {
    onAttachmentsChosen([new File(["x"], "참고.pdf", { type: "application/pdf" })]);
    await requestMinutes({ origin: "upload" }, null, -1);
    const bg = deviceNotices.get().items["req:demo-bg-1"];
    assert.ok(bg, "a background notice must remain for the failed request");
    assert.equal(bg.state.kind, "halted");
    const bgBody = noticeView(bg).body;
    assert.match(bgBody, /참고\.pdf/);
    assert.match(bgBody, new RegExp(REASON));
    assert.match(bgBody, /회의를 열어/);
  });
});
