import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { liveStore } from "../../lib/live.ts";
import { forgetIntake } from "../../lib/intake.ts";
import { reg } from "../../registry.ts";
import { flowStore } from "./flow-store.ts";
import { bindNote, noteStore } from "../note/note-store.ts";
import type { Session } from "../../types.ts";
import { clock, device, newMeeting, recoverLast, startRecording, stopRecording } from "./flow.ts";
import { ensurePrepared, restorePrepared } from "./prepared.ts";

const globals = ["window", "navigator", "localStorage", "document", "MediaRecorder", "HTMLTextAreaElement", "HTMLInputElement"] as const;
const descriptors = globals.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));
const tick = () => new Promise((r) => setTimeout(r, 5));
const deviceSid = (): string | null => { const d = device(); return d.at === "meeting" ? d.sid : null; };
const INTAKE = "https://intake.example";

class FakeRecorder {
  state = "recording";
  ondataavailable: ((evt: { data: Blob }) => null) | null = null;
  onstop: (() => void) | null = null;
  onerror: (() => void) | null = null;
  start() {
    setTimeout(() => this.ondataavailable?.({ data: new Blob(["synthetic chunk"]) }), 0);
  }
  stop() {
    this.state = "inactive";
    this.onstop?.();
  }
}

describe("cloud recording binds the device note from the start (#794)", () => {
  let prepareSid: string | null;
  let statusSid: string | null;
  let hangPrepare: boolean;
  let startBodies: Record<string, unknown>[];
  let fifteenFired: number;
  const originalReg = { ...reg };

  async function waitFor(fn: () => boolean): Promise<void> {
    for (let i = 0; i < 40 && !fn(); i++) await tick();
  }

  beforeEach(async () => {
    const storage = new Map<string, string>();
    storage.set("realminute-intake", JSON.stringify({
      url: INTAKE, key: "k1", expiresAt: 4102444800, record: true,
    }));
    fifteenFired = 0;
    Object.defineProperty(globalThis, "window", { configurable: true, value: {
      setTimeout: (fn: (...a: never[]) => void, ms?: number) => {
        const d = typeof ms === "number" ? ms : 0;
        if (d >= 5000) {
          if (d === 15000 && fifteenFired === 0) { fifteenFired += 1; return setTimeout(fn, 0); }
          if (d <= 10000) return setTimeout(fn, 0);
          return 0;
        }
        return setTimeout(fn, 0);
      },
      clearTimeout: (id: unknown) => clearTimeout(id as never),
      setInterval: () => 0, clearInterval,
      confirm: () => false,
      addEventListener: () => {}, removeEventListener: () => {},
    } });
    Object.defineProperty(globalThis, "navigator", { configurable: true, value: {
      onLine: true, mediaDevices: { getUserMedia: async () => ({ getTracks: () => [], getAudioTracks: () => [] }) },
    } });
    Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
      getItem: (k: string) => storage.get(k) ?? null,
      setItem: (k: string, v: string) => { storage.set(k, v); },
      removeItem: (k: string) => { storage.delete(k); },
      length: 0, key: () => null,
    } });
    Object.defineProperty(globalThis, "document", { configurable: true, value: { activeElement: null, addEventListener: () => {}, removeEventListener: () => {} } });
    Object.defineProperty(globalThis, "MediaRecorder", { configurable: true, value: FakeRecorder });
    if (!("HTMLTextAreaElement" in globalThis)) Object.defineProperty(globalThis, "HTMLTextAreaElement", { configurable: true, value: class {} });
    if (!("HTMLInputElement" in globalThis)) Object.defineProperty(globalThis, "HTMLInputElement", { configurable: true, value: class {} });
    Object.assign(reg, originalReg);
    reg.past = { ...reg.past, refreshSessions: async () => {}, openLocal: async () => {}, openDetail: async (sid: string) => {
      await bindNote({ session_id: sid, status: "preparing", title: "" } as Session, []);
    } };
    liveStore.set({ link: "up" });
    flowStore.set({ isRecording: false, recordingSid: null, preparedSid: null });
    prepareSid = null;
    statusSid = null;
    hangPrepare = false;
    startBodies = [];
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      if (typeof url === "string" && url.startsWith(INTAKE)) {
        const u = new URL(url);
        if (u.pathname.endsWith("/start") && init?.method === "PUT") {
          try { startBodies.push(JSON.parse(init.body as string)); } catch {}
        }
        if (!init?.method || init.method === "GET") {
          return Response.json({ ok: true, parts: [], ...(typeof statusSid === "string" ? { session_id: statusSid, done: true } : {}) });
        }
        return Response.json({ ok: true });
      }
      const u = new URL(url, "http://localhost");
      const body = typeof init?.body === "string" ? JSON.parse(init.body) : null;
      if (u.pathname.endsWith("/start") && body?.prepare) {
        if (hangPrepare) return new Promise((_, reject) => {
          const onAbort = () => reject(new DOMException("The operation was aborted.", "AbortError"));
          if (init?.signal?.aborted) onAbort();
          else init?.signal?.addEventListener("abort", onAbort, { once: true });
        });
        return Response.json({ ok: true, session_id: prepareSid });
      }
      if (u.pathname.endsWith("/session")) {
        const id = u.searchParams.get("id");
        return Response.json({ ok: true, session: { session_id: id, status: "preparing" } });
      }
      if (u.pathname.endsWith("/transcribe")) return Response.json({ ok: true, job_id: "job-794" });
      if (u.pathname.endsWith("/job")) return Response.json({ ok: true, job: { session_id: "x", stage: "awaiting_answer", result: {} } });
      return Response.json({ ok: true });
    });
    const { attachStore } = await import("./flow.ts");
    attachStore.set({ items: [] });
  });
  afterEach(async () => {
    if (flowStore.get().isRecording) {
      try { statusSid = statusSid ?? prepareSid; await stopRecording(); } catch {}
    }
    try { await bindNote(null, []); } catch {}
    flowStore.set({ isRecording: false, recordingSid: null, preparedSid: null });
    mock.restoreAll();
    forgetIntake();
    Object.assign(reg, originalReg);
    globals.forEach((key, index) => {
      const descriptor = descriptors[index];
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else Reflect.deleteProperty(globalThis, key);
    });
  });

  it("cloud start without a prepared meeting still binds the device note from the start", async () => {
    prepareSid = "prepared-794-start";
    statusSid = null;
    assert.equal(flowStore.get().preparedSid, null);
    await startRecording();
    await tick();
    assert.equal(flowStore.get().isRecording, true);
    assert.equal(flowStore.get().preparedSid, prepareSid);
    assert.deepEqual(device(), { at: "meeting", sid: prepareSid, phase: "recording", backupOf: null });
    const handed = startBodies.map((b) => (b as { start?: { prepared_session_id?: unknown } }).start?.prepared_session_id);
    assert.ok(handed.includes(prepareSid), "the cloud start hands over the prepared meeting");
  });

  it("cloud start with a prepared meeting follows the adopted session", async () => {
    prepareSid = "prepared-794-adopted";
    statusSid = prepareSid;
    assert.equal(await ensurePrepared(), prepareSid);
    await startRecording();
    await waitFor(() => flowStore.get().recordingSid !== null);
    assert.equal(flowStore.get().isRecording, true);
    assert.equal(flowStore.get().recordingSid, prepareSid);
    assert.equal(deviceSid(), prepareSid, "the device meeting is the server session");
  });

  it("memo stamps use the device clock while the server row still says preparing", async () => {
    prepareSid = "prepared-794-stamp";
    statusSid = prepareSid;
    assert.equal(await ensurePrepared(), prepareSid);
    await reg.past.openDetail(prepareSid);
    assert.deepEqual(clock()?.source, "pre");
    await startRecording();
    await waitFor(() => flowStore.get().recordingSid !== null);
    assert.equal(noteStore.get().sid, prepareSid);
    assert.equal(flowStore.get().recordingSid, prepareSid);
    assert.equal(clock()?.source, "recording");
  });

  it("a new-meeting request mid-recording opens the recording meeting and cannot move the binding", async () => {
    prepareSid = "prepared-794-dock";
    statusSid = prepareSid;
    assert.equal(await ensurePrepared(), prepareSid);
    await reg.past.openDetail(prepareSid);
    await startRecording();
    await waitFor(() => flowStore.get().recordingSid !== null);
    const opened: string[] = [];
    reg.past = { ...reg.past, openDetail: async (sid: string) => { opened.push(sid); } };
    await newMeeting();
    await tick();
    assert.equal(flowStore.get().isRecording, true);
    assert.deepEqual(opened, [prepareSid]);
    assert.equal(deviceSid(), prepareSid);
    assert.equal(noteStore.get().sid, prepareSid);
    assert.equal(flowStore.get().preparedSid, prepareSid);
  });

  it("reload mid-recording resumes the cloud job on the server session", async () => {
    const { outbox } = await import("../../lib/outbox.ts");
    const { setPrepared } = await import("./prepared.ts");
    prepareSid = "prepared-794-reload";
    setPrepared(prepareSid);
    flowStore.set({ isRecording: false, recordingSid: null, preparedSid: null });
    await restorePrepared();
    assert.equal(flowStore.get().preparedSid, prepareSid);
    const saved = { key: "cloud-794-reload", origin: "recording" as const, sid: null,
      step: "recording" as const, produced: 0, elapsedSec: 0, stopBody: {}, forceShort: false,
      extraPaths: [], attachments: [], updatedAt: 1,
      cloudStart: { title: "Synthetic reload recording", prepared_session_id: prepareSid } };
    mock.method(outbox, "jobs", async () => [saved]);
    mock.method(outbox, "putJob", async () => {});
    const dropped = mock.method(outbox, "delJob", async () => {});
    mock.method(outbox, "chunks", async () => []);
    mock.method(outbox, "delChunks", async () => {});
    statusSid = prepareSid;
    await recoverLast();
    assert.equal(dropped.mock.callCount(), 1, "the resumed job finishes once the handoff is confirmed");
    assert.equal(flowStore.get().recordingSid, prepareSid, "the resumed job remembers the server session");
    assert.equal(deviceSid(), prepareSid, "the device meeting is the one the recording lands in");
  });

  it("a hanging prepare request never blocks cloud start", { timeout: 10_000 }, async (t) => {
    const testLifetime = setTimeout(() => {}, 30_000);
    t.after(() => clearTimeout(testLifetime));
    prepareSid = "prepared-794-hang";
    hangPrepare = true;
    statusSid = null;
    await startRecording();
    await tick();
    assert.equal(flowStore.get().isRecording, true, "recording starts without the meeting id");
    assert.equal(device().at, "local", "no meeting id exists anywhere, so the device note is local");
    hangPrepare = false;
    statusSid = prepareSid;
    await stopRecording();
    await startRecording();
    await tick();
    assert.equal(flowStore.get().isRecording, true);
    assert.equal(deviceSid(), prepareSid);
  });
});
