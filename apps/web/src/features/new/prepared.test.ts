import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { liveStore } from "../../lib/live.ts";
import { reg } from "../../registry.ts";
import { flowStore } from "./flow-store.ts";
import { device, newMeeting, onFileChosen, startRecording, uploadAndMake } from "./flow.ts";
import { ensurePrepared, restorePrepared, setPrepared } from "./prepared.ts";
import { forgetIntake } from "../../lib/intake.ts";
import { stopRecording } from "./flow.ts";

const initialFlow = structuredClone(flowStore.get());
const originalReg = { ...reg };
const globals = ["window", "navigator", "localStorage", "MediaRecorder"] as const;
const descriptors = globals.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));
type Call = { path: string; query: URLSearchParams; body: Record<string, unknown> | null };

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}

describe("「+ 새 회의」 makes the meeting on the server (#228 C)", () => {
  let calls: Call[];
  let openDetail: ReturnType<typeof mock.fn<(sid: string) => Promise<void>>>;
  let openLocal: ReturnType<typeof mock.fn<() => Promise<void>>>;
  beforeEach(() => {
    flowStore.set(structuredClone(initialFlow));
    Object.assign(reg, originalReg);
    const storage = new Map<string, string>();
    Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
      getItem: (key: string) => storage.get(key) ?? null,
      setItem: (key: string, value: string) => storage.set(key, value),
      removeItem: (key: string) => storage.delete(key),
    } });
    Object.defineProperty(globalThis, "window", { configurable: true, value: {
      setTimeout: (fn: () => void) => setTimeout(fn, 0), clearTimeout, setInterval: () => 0, clearInterval,
      confirm: () => true,
    } });
    Object.defineProperty(globalThis, "navigator", { configurable: true, value: {
      onLine: true, mediaDevices: { getUserMedia: async () => ({ getTracks: () => [] }) },
    } });
    Object.defineProperty(globalThis, "MediaRecorder", { configurable: true, value: class { start() {} } });
    openDetail = mock.fn(async (_sid: string) => {});
    openLocal = mock.fn(async () => {});
    reg.past = { ...reg.past, refreshSessions: async () => {}, openDetail, openLocal };
    calls = [];
    let cloudSealed = false;
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const u = new URL(url, "http://localhost");
      const body = typeof init?.body === "string" ? JSON.parse(init.body) : null;
      calls.push({ path: u.pathname, query: u.searchParams, body });
      if (u.hostname === "intake.example") {
        if (u.pathname.endsWith("/seal") && init?.method === "POST") cloudSealed = true;
        return Response.json({ ok: true, ...(cloudSealed && (!init?.method || init.method === "GET") ? { done: true, session_id: "prepared-a" } : {}) });
      }
      if (u.pathname.endsWith("/start")) {
        return Response.json({ ok: true, session_id: body?.prepare ? "prepared-a" : body?.prepared_session_id ?? "new-b" });
      }
      if (u.pathname.endsWith("/session")) return Response.json({ ok: true, session: { session_id: "prepared-a", status: "preparing" } });
      if (u.pathname.endsWith("/upload")) return Response.json({ ok: true, session_id: u.searchParams.get("prepared_session_id") ?? "upload-c" });
      if (u.pathname.endsWith("/transcribe")) return Response.json({ ok: true, job_id: "job-c" });
      if (u.pathname.endsWith("/job")) return Response.json({ ok: true, job: { session_id: "x", stage: "awaiting_answer", result: {} } });
      return Response.json({ ok: true });
    });
    liveStore.set({ link: "up" });
    setPrepared(null);
  });
  afterEach(() => {
    forgetIntake();
    mock.restoreAll();
    liveStore.set({ link: "connecting" });
    Object.assign(reg, originalReg);
    globals.forEach((key, index) => {
      const descriptor = descriptors[index];
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else Reflect.deleteProperty(globalThis, key);
    });
  });

  it("opens one preparing meeting and reuses it on the next press", async () => {
    await newMeeting();
    await newMeeting();
    const starts = calls.filter((c) => c.path.endsWith("/start"));
    assert.equal(starts.length, 1);
    assert.equal(starts[0].body?.prepare, true);
    assert.equal(flowStore.get().preparedSid, "prepared-a");
    assert.deepEqual(openDetail.mock.calls.map((c) => c.arguments[0]), ["prepared-a", "prepared-a"]);
    assert.equal(openLocal.mock.callCount(), 0);
    assert.deepEqual(device(), { at: "meeting", sid: "prepared-a", phase: "preparing", backupOf: null });
  });

  it("opens the device note when the meeting server is not reachable", async () => {
    liveStore.set({ link: "down" });
    assert.equal(await ensurePrepared(), null);
    await newMeeting();
    assert.equal(calls.length, 0);
    assert.equal(openLocal.mock.callCount(), 1);
    assert.equal(openDetail.mock.callCount(), 0);
    assert.equal(flowStore.get().preparedSid, null);
  });

  it("hands the preparing meeting to the recording", async () => {
    await ensurePrepared();
    await startRecording();
    const start = calls.filter((c) => c.path.endsWith("/start"))[1];
    assert.equal(start.body?.prepared_session_id, "prepared-a");
    assert.equal(flowStore.get().recordingSid, "prepared-a");
    assert.equal(flowStore.get().preparedSid, null);
  });

  for (const cloud of [false, true]) {
    it(`hides 「녹음 취소」 from a recorder who cannot cancel the meeting (${cloud ? "cloud" : "direct"} start)`, async () => {
      if (cloud) await cloudSetup();
      else await ensurePrepared();
      const real = globalThis.fetch;
      mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
        const body = typeof init?.body === "string" ? JSON.parse(init.body) : null;
        if (body?.prepared_session_id && new URL(url, "http://localhost").pathname.endsWith("/start")) {
          return Response.json({ ok: true, adopted: true, session_id: "prepared-a", can_discard: false,
            session: { prepared_by: { relay_item: body.relay_item } } });
        }
        return real(url, init);
      });
      try {
        await startRecording();
        await new Promise((resolve) => setTimeout(resolve, 20));
        assert.equal(flowStore.get().isRecording, true);
        assert.equal(flowStore.get().discardBlocked, true);
      } finally {
        await stopRecording();
      }
    });
  }

  it("hides 「녹음 취소」 after a cloud start whose adoption reply was lost", async () => {
    await cloudSetup();
    const real = globalThis.fetch;
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const u = new URL(url, "http://localhost");
      const body = typeof init?.body === "string" ? JSON.parse(init.body) : null;
      if (body?.adopt_only) return new Promise<Response>(() => {});
      if (u.searchParams.has("finish_check")) {
        return Response.json({ ok: true, session: { session_id: "prepared-a", status: "recording", can_discard: false } });
      }
      if (u.hostname === "intake.example" && (init?.method ?? "GET") === "GET" && flowStore.get().isRecording) {
        return Response.json({ ok: true, session_id: "prepared-a" });
      }
      return real(url, init);
    });
    try {
      await startRecording();
      await new Promise((resolve) => setTimeout(resolve, 40));
      assert.equal(flowStore.get().discardBlocked, true);
    } finally {
      await stopRecording();
    }
  });

  it("ends rather than cancels a meeting it cannot cancel when the recorder fails to start", async () => {
    await ensurePrepared();
    Object.defineProperty(globalThis, "MediaRecorder", { configurable: true, value: class { start() { throw new Error("synthetic recorder failure"); } } });
    const real = globalThis.fetch;
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const body = typeof init?.body === "string" ? JSON.parse(init.body) : null;
      const answer = await real(url, init);
      return body?.prepared_session_id && new URL(url, "http://localhost").pathname.endsWith("/start")
        ? Response.json({ ok: true, adopted: true, session_id: "prepared-a", can_discard: false })
        : answer;
    });
    await startRecording();
    await new Promise((resolve) => setTimeout(resolve, 30));
    assert.equal(flowStore.get().isRecording, false);
    assert.equal(calls.some((c) => c.path.endsWith("/discard")), false);
    assert.equal(calls.find((c) => c.path.endsWith("/stop"))?.body?.session_id, "prepared-a");
    assert.equal(calls.find((c) => c.path.endsWith("/stop"))?.body?.interrupted, true);
  });

  it("hands the preparing meeting to an uploaded file", async () => {
    await ensurePrepared();
    onFileChosen(new File(["synthetic audio"], "meeting-c.wav", { type: "audio/wav" }));
    await uploadAndMake({ force_short: true });
    const upload = calls.find((c) => c.path.endsWith("/upload"));
    assert.equal(upload?.query.get("prepared_session_id"), "prepared-a");
    assert.equal(flowStore.get().preparedSid, null);
  });

  it("forgets a prepared meeting that is no longer preparing after a reload", async () => {
    setPrepared("prepared-a");
    flowStore.set({ preparedSid: null });  // 새로 고친 창
    assert.equal(await restorePrepared(), "prepared-a");
    assert.equal(flowStore.get().preparedSid, "prepared-a");
    mock.restoreAll();
    mock.method(globalThis, "fetch", async () => Response.json({ ok: true, session: { session_id: "prepared-a", status: "recording" } }));
    assert.equal(await restorePrepared(), null);
    assert.equal(flowStore.get().preparedSid, null);
  });

  const cloudSetup = async () => {
    await ensurePrepared();
    localStorage.setItem("realminute-intake", JSON.stringify({
      url: "https://intake.example", key: "demo-key", expiresAt: Date.now() / 1000 + 86400, record: true }));
    Object.defineProperty(globalThis, "MediaRecorder", { configurable: true, value: class {
      ondataavailable: ((e: { data: Blob }) => void) | null = null;
      start() { setTimeout(() => this.ondataavailable?.({ data: new Blob(["synthetic chunk"]) }), 0); }
    } });
  };
  const adoptCalls = () => calls.filter((c) => c.path.endsWith("/start") && c.body?.adopt_only === true);

  for (const reply of ["matched", "different meeting", "different recording", "missing"] as const) {
    it(`resolves the recording session with an adoption response that is ${reply}`, async () => {
      await cloudSetup();
      const fallback = deferred<Response>();
      const lookup = deferred<void>();
      const real = globalThis.fetch;
      mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
        const u = new URL(url, "http://localhost");
        const body = typeof init?.body === "string" ? JSON.parse(init.body) : null;
        if (body?.adopt_only) {
          if (reply === "missing") return new Promise<Response>(() => {});
          return Response.json({
            ok: true, adopted: true, session_id: reply === "different meeting" ? "prepared-other" : "prepared-a",
            session: { prepared_by: { relay_item: reply === "different recording" ? "other-recording" : body.relay_item } },
          });
        }
        if (flowStore.get().isRecording && u.hostname === "intake.example" && (init?.method ?? "GET") === "GET") {
          lookup.resolve();
          return fallback.promise;
        }
        return real(url, init);
      });
      try {
        await startRecording();
        await new Promise((resolve) => setTimeout(resolve, 20));
        assert.equal(flowStore.get().recordingSourceSid, reply === "matched" ? "prepared-a" : null);
        if (reply !== "matched") {
          await Promise.race([lookup.promise, new Promise((_, reject) => setTimeout(() => reject(Error("No immediate intake lookup")), 100))]);
          fallback.resolve(Response.json({ ok: true, session_id: "prepared-a" }));
          await new Promise((resolve) => setTimeout(resolve, 20));
          assert.equal(flowStore.get().recordingSourceSid, "prepared-a");
        }
      } finally {
        fallback.resolve(Response.json({ ok: true, session_id: "prepared-a" }));
        await stopRecording();
      }
    });
  }

  it("ignores a valid adoption response for a previous recording", async () => {
    await cloudSetup();
    const previous = deferred<Response>();
    let previousItem = "";
    const real = globalThis.fetch;
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const u = new URL(url, "http://localhost");
      const body = typeof init?.body === "string" ? JSON.parse(init.body) : null;
      if (body?.adopt_only) {
        if (previousItem) return new Promise<Response>(() => {});
        previousItem = body.relay_item;
        return previous.promise;
      }
      if (u.hostname === "intake.example" && (init?.method ?? "GET") === "GET" && flowStore.get().isRecording) {
        return Response.json({ ok: true });
      }
      return real(url, init);
    });
    try {
      await startRecording();
      assert.ok(previousItem);
      await new Promise((resolve) => setTimeout(resolve, 20));
      await stopRecording();
      setPrepared("prepared-a");
      await startRecording();
      previous.resolve(Response.json({
        ok: true, adopted: true, session_id: "prepared-a",
        session: { prepared_by: { relay_item: previousItem } },
      }));
      await new Promise((resolve) => setTimeout(resolve, 20));
      assert.equal(flowStore.get().isRecording, true);
      assert.equal(flowStore.get().recordingSourceSid, null);
    } finally {
      if (flowStore.get().isRecording) await stopRecording();
    }
  });

  it("marks the prepared meeting as recording on the server when a cloud recording starts (#816)", async () => {
    await cloudSetup();
    await startRecording();
    await new Promise((r) => setTimeout(r, 20));
    assert.equal(adoptCalls().length, 1);
    const adopt = adoptCalls()[0].body!;
    const intakeStart = calls.find((c) => c.path.includes("/intake/") && c.path.endsWith("/start"));
    assert.equal(adopt.prepared_session_id, "prepared-a");
    assert.equal(adopt.relay, "cloud");
    assert.ok(typeof adopt.relay_item === "string" && intakeStart!.path.includes(adopt.relay_item));
    assert.equal(adopt.title, undefined);
    assert.equal(adopt.prepare, undefined);
    const finishing = stopRecording();
    await new Promise((r) => setTimeout(r, 20));
    await finishing;
  });

  it("starts the cloud recording even when the server never answers the adoption (#816)", async () => {
    await cloudSetup();
    const real = globalThis.fetch;
    mock.method(globalThis, "fetch", (url: string, init?: RequestInit) => {
      const body = typeof init?.body === "string" ? JSON.parse(init.body) : null;
      if (body?.adopt_only) {
        calls.push({ path: new URL(url, "http://localhost").pathname, query: new URLSearchParams(), body });
        return new Promise<Response>(() => {});
      }
      return real(url, init);
    });
    await startRecording();
    await new Promise((r) => setTimeout(r, 20));
    assert.equal(adoptCalls().length, 1);
    assert.equal(flowStore.get().isRecording, true);
    assert.ok(calls.some((c) => c.path.includes("/intake/") && c.path.endsWith("/start")));
    const finishing = stopRecording();
    await new Promise((r) => setTimeout(r, 20));
    await finishing;
  });

  it("starts the cloud recording when the adoption is refused, and asks nothing when the server is down (#816)", async () => {
    await cloudSetup();
    const real = globalThis.fetch;
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const body = typeof init?.body === "string" ? JSON.parse(init.body) : null;
      if (body?.adopt_only) {
        calls.push({ path: new URL(url, "http://localhost").pathname, query: new URLSearchParams(), body });
        return Response.json({ ok: false, block: "already-started" }, { status: 409 });
      }
      return real(url, init);
    });
    await startRecording();
    await new Promise((r) => setTimeout(r, 20));
    assert.equal(flowStore.get().isRecording, true);
    assert.ok(calls.some((c) => c.path.includes("/intake/") && c.path.endsWith("/start")));
    const finishing = stopRecording();
    await new Promise((r) => setTimeout(r, 20));
    await finishing;
    calls.length = 0;
    liveStore.set({ link: "down" });
    setPrepared("prepared-a");
    await startRecording();
    await new Promise((r) => setTimeout(r, 20));
    assert.equal(adoptCalls().length, 0);
    const stopping = stopRecording();
    await new Promise((r) => setTimeout(r, 20));
    await stopping;
  });

  it("keeps a cloud recording on the preparing meeting until the server opens it", async () => {
    await ensurePrepared();
    localStorage.setItem("realminute-intake", JSON.stringify({
      url: "https://intake.example", key: "demo-key", expiresAt: Date.now() / 1000 + 86400, record: true }));
    Object.defineProperty(globalThis, "MediaRecorder", { configurable: true, value: class {
      ondataavailable: ((e: { data: Blob }) => void) | null = null;
      start() { setTimeout(() => this.ondataavailable?.({ data: new Blob(["synthetic chunk"]) }), 0); }
    } });
    await startRecording();
    await new Promise((r) => setTimeout(r, 20));
    const start = calls.find((c) => c.path.endsWith("/start") && c.path.includes("/intake/"));
    assert.equal((start?.body?.start as Record<string, unknown>)?.prepared_session_id, "prepared-a");
    // 서버가 회의를 열기 전: 녹음 세션은 아직 모르지만 이 기기 노트는 준비 중 회의에 붙어 있다.
    assert.equal(flowStore.get().recordingSid, null);
    assert.equal(flowStore.get().preparedSid, "prepared-a");
    assert.deepEqual(device(), { at: "meeting", sid: "prepared-a", phase: "recording", backupOf: null });
    const finishing = stopRecording();
    await new Promise((r) => setTimeout(r, 20));
    assert.equal(flowStore.get().preparedSid, null);  // 마친 뒤 다시 붙지 않는다
    await finishing;
  });
});
