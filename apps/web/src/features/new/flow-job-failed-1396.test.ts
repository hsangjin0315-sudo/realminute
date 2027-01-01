import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { reg } from "../../registry.ts";
import { bindNote, noteStore } from "../note/note-store.ts";
import { clearLocalNote } from "../note/local-note.ts";
import { pastStore } from "../past/past-store.ts";
import { flowStore } from "./flow-store.ts";
import { pollJob } from "./flow.ts";

const initialFlow = structuredClone(flowStore.get());
const initialNote = structuredClone(noteStore.get());
const initialPast = structuredClone(pastStore.get());
const originalReg = { ...reg };
const globals = ["window", "navigator", "localStorage"] as const;
const descriptors = globals.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));

describe("failed minutes job keeps its cause on the new-meeting dock", () => {
  beforeEach(() => {
    flowStore.set(initialFlow);
    pastStore.set(structuredClone(initialPast));
    clearLocalNote();
    noteStore.set(structuredClone(initialNote));
    Object.assign(reg, originalReg);
    const storage = new Map<string, string>();
    Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
      getItem: (key: string) => storage.get(key) ?? null,
      setItem: (key: string, value: string) => storage.set(key, value),
      removeItem: (key: string) => storage.delete(key),
    } });
    Object.defineProperty(globalThis, "window", { configurable: true, value: {
      setTimeout: (fn: () => void) => setTimeout(fn, 0), clearTimeout,
      setInterval: () => 0, clearInterval,
    } });
    Object.defineProperty(globalThis, "navigator", { configurable: true, value: {
      onLine: true, mediaDevices: { getUserMedia: async () => ({ getTracks: () => [] }) },
    } });
    reg.past = {
      ...reg.past, refreshSessions: async () => {}, openDetail: mock.fn(async () => {}),
      openLocal: async () => {},
    };
    let sid: string | null = "meeting-a";
    reg.wsPast = {
      sid: () => sid, bind: (next: string) => { sid = next; },
      reveal: mock.fn(), hide: mock.fn(), onStageChange: mock.fn(),
      refreshChat: async () => {}, refreshDoc: async () => {}, refreshWikiStatus: async () => {},
    };
  });
  afterEach(async () => {
    mock.restoreAll();
    Object.assign(reg, originalReg);
    await bindNote(null, []);
    clearLocalNote();
    globals.forEach((key, index) => {
      const descriptor = descriptors[index];
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else Reflect.deleteProperty(globalThis, key);
    });
  });

  it("keeps the polled cause and names the next step when the recovery lookup fails", async () => {
    mock.method(globalThis, "fetch", async (url: string) => {
      const path = new URL(url, "http://localhost").pathname;
      if (path.endsWith("/recovery/status")) throw new TypeError("offline");
      return Response.json({ ok: true, job: { session_id: "meeting-a", stage: "failed", error: "합성 서버 원인", result: {} } });
    });
    flowStore.set({ isRecording: false, recordingSid: "meeting-a" });
    await pollJob("job-failed-cause");
    const text = flowStore.get().stateText;
    assert.ok(text.includes("· 사유: 합성 서버 원인"), `dock keeps the polled cause: ${text}`);
    assert.ok(text.includes("목록에서"), `dock names where to go next: ${text}`);
  });

  it("prefers the recovery detail when the lookup succeeds", async () => {
    mock.method(globalThis, "fetch", async (url: string) => {
      const path = new URL(url, "http://localhost").pathname;
      if (path.endsWith("/recovery/status")) return Response.json({ ok: true, action_detail: "합성 복구 안내" });
      return Response.json({ ok: true, job: { session_id: "meeting-a", stage: "unclear_retry_needed", error: "합성 서버 원인", result: {} } });
    });
    flowStore.set({ isRecording: false, recordingSid: "meeting-a" });
    await pollJob("job-failed-recovery");
    const text = flowStore.get().stateText;
    assert.ok(text.includes("합성 복구 안내"), `dock shows the recovery detail: ${text}`);
    assert.ok(text.includes("목록에서"), `dock names where to go next: ${text}`);
  });

  it("still names the next step when neither a detail nor a cause is in hand", async () => {
    mock.method(globalThis, "fetch", async (url: string) => {
      const path = new URL(url, "http://localhost").pathname;
      if (path.endsWith("/recovery/status")) return Response.json({ ok: true });
      return Response.json({ ok: true, job: { session_id: "meeting-a", stage: "failed", result: {} } });
    });
    flowStore.set({ isRecording: false, recordingSid: "meeting-a" });
    await pollJob("job-failed-bare");
    const text = flowStore.get().stateText;
    assert.equal(text, "문제 발생: 작업이 끝나지 못했습니다. 목록에서 이 회의를 열어 다시 시도하세요.");
  });
});
