import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { config } from "../../lib/config.ts";
import { reg } from "../../registry.ts";
import { noteStore } from "../note/note-store.ts";
import { flowStore } from "./flow-store.ts";
import { attachStore, cancelRecording, recoverLast, startRecording, stopRecording } from "./flow.ts";

const initialFlow = structuredClone(flowStore.get());
const initialNote = structuredClone(noteStore.get());
const originalReg = { ...reg };
const initialUser = config.userEmail;
const globals = ["window", "navigator", "localStorage", "MediaRecorder"] as const;
const descriptors = globals.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));

class FakeRecorder {
  static last: FakeRecorder;
  state = "recording";
  ondataavailable: ((evt: { data: Blob }) => void) | null = null;
  onstop: (() => void) | null = null;
  constructor() { FakeRecorder.last = this; }
  start() {}
  requestData() {}
  stop() { this.state = "inactive"; this.onstop?.(); }
}
const track = { readyState: "live", addEventListener() {}, removeEventListener() {}, stop() {} };

describe("a guest's stop", () => {
  let paths: string[] = [];
  beforeEach(() => {
    flowStore.set({ ...initialFlow, shortConfirmSec: 0 });
    noteStore.set(structuredClone(initialNote));
    attachStore.set({ items: [] });
    paths = [];
    config.userEmail = "guest@example.com";
    const storage = new Map<string, string>();
    Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
      getItem: (key: string) => storage.get(key) ?? null,
      setItem: (key: string, value: string) => storage.set(key, value),
      removeItem: (key: string) => storage.delete(key),
    } });
    Object.defineProperty(globalThis, "window", { configurable: true, value: {
      setTimeout: (fn: () => void) => setTimeout(fn, 0), clearTimeout, setInterval: () => 0, clearInterval,
      addEventListener: () => {}, removeEventListener: () => {},
    } });
    Object.defineProperty(globalThis, "navigator", { configurable: true, value: {
      onLine: true,
      mediaDevices: { getUserMedia: async () => ({ getTracks: () => [track], getAudioTracks: () => [track] }) },
    } });
    Object.defineProperty(globalThis, "MediaRecorder", { configurable: true, value: FakeRecorder });
    reg.past = { ...reg.past, refreshSessions: async () => {}, openDetail: mock.fn(async () => {}) };
  });
  afterEach(() => {
    mock.restoreAll();
    config.userEmail = initialUser;
    Object.assign(reg, originalReg);
    globals.forEach((key, index) => {
      const descriptor = descriptors[index];
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else Reflect.deleteProperty(globalThis, key);
    });
  });

  for (const [minutes, text] of [
    ["requested", "회의록을 만들고 있습니다."],
    ["skipped", "회의록은 만들지 않았습니다."],
    ["failed", "회의록 만들기를 시작하지 못했습니다."],
  ]) {
    it(`ends without asking for minutes when the server answers ${minutes}`, async () => {
      mock.method(globalThis, "fetch", async (url: string) => {
        const path = new URL(url, "http://localhost").pathname;
        paths.push(path);
        if (path.endsWith("/stop")) return Response.json({ ok: true, minutes });
        if (path.endsWith("/start")) return Response.json({ ok: true, session_id: `guest-${minutes}` });
        return Response.json({ ok: true });
      });
      await startRecording();
      FakeRecorder.last.ondataavailable?.({ data: new Blob(["c0"]) });
      await stopRecording();
      await new Promise((r) => setTimeout(r, 100));
      assert.ok(paths.some((p) => p.endsWith("/stop")));
      assert.ok(!paths.some((p) => p.endsWith("/transcribe")), paths.join());
      assert.ok(flowStore.get().stateText.includes(text), flowStore.get().stateText);
    });
  }

  for (const [receipt, cleared] of [["matching", true], ["different", false]] as const) {
    it(`with every meeting read refused, a ${receipt} receipt decides whether the device copy is cleared`, async () => {
      const { outbox } = await import("../../lib/outbox.ts");
      const sid = `guest-device-${receipt}`;
      const blob = new Blob(["c0"]);
      const saved = { key: sid, origin: "recording" as const, step: "stop" as const, devicePrincipal: "p".repeat(64),
        sid, produced: 1, elapsedSec: 120, stopBody: {}, forceShort: false, extraPaths: [], attachments: [], updatedAt: 1 };
      let copies = 0;
      mock.method(outbox, "jobs", async () => [saved]);
      mock.method(outbox, "chunks", async () => []);
      mock.method(outbox, "chunkInventory", async () => [{ sid, seq: 0, blob }]);
      mock.method(outbox, "putJob", async () => {});
      mock.method(outbox, "delJob", async () => {});
      mock.method(outbox, "delChunks", async () => { copies++; });
      mock.method(outbox, "clearRecording", async () => { copies++; return true; });
      mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
        const path = new URL(url, "http://localhost").pathname;
        paths.push(`${init?.method ?? "GET"} ${path}`);
        if ((init?.method ?? "GET") === "GET") return Response.json({ ok: false, error: "없음" }, { status: 404 });
        const sha = createHash("sha256").update(receipt === "matching" ? "c0" : "xx").digest("hex");
        return Response.json({ ok: true, minutes: "requested",
          device_receipts: { complete: true, receipts: { 0: { len: 2, sha } } } });
      });
      await recoverLast();
      await new Promise((r) => setTimeout(r, 300));
      assert.ok(paths.some((p) => p.endsWith("/stop")), paths.join());
      assert.ok(!paths.some((p) => p.endsWith("/transcribe") || p.endsWith("/discard")), paths.join());
      assert.equal(copies > 0, cleared, paths.join());
    });
  }

  const block = (id: string, text: string) => ({ id, text, clockTs: "", audioSec: null, source: "none" as const, updatedTs: "" });
  const wire = (id: string, text: string) => ({ id, text, clock_ts: "", audio_sec: null, source: "none", updated_ts: "" });
  const settle = (ms = 300) => new Promise((r) => setTimeout(r, ms));

  function memoryOutbox(outbox: Record<string, unknown>) {
    const jobs = new Map<string, any>();
    const chunks: any[] = [];
    const put = async (j: any) => { jobs.set(j.key, structuredClone(j)); return j.key; };
    mock.method(outbox as any, "jobs", async () => [...jobs.values()]);
    mock.method(outbox as any, "putJob", put);
    mock.method(outbox as any, "delJob", async (key: string) => { jobs.delete(key); });
    mock.method(outbox as any, "clearRecording", async (key: string) => { jobs.delete(key); return true; });
    mock.method(outbox as any, "putRecordingChunk", async (c: any, j: any) => { chunks.push(c); await put(j); return true; });
    mock.method(outbox as any, "chunks", async (sid: string) => chunks.filter((c) => c.sid === sid));
    mock.method(outbox as any, "chunkInventory", async (sid: string) => chunks.filter((c) => c.sid === sid));
    mock.method(outbox as any, "delChunk", async () => {});
    mock.method(outbox as any, "delChunks", async () => {});
    return jobs;
  }

  it("sends a memo written while cut off with the stop when the meeting cannot be read", async () => {
    const { outbox } = await import("../../lib/outbox.ts");
    const { readLocalNote, writeLocalNote, EMPTY_LOCAL_INFO } = await import("../note/local-note.ts");
    memoryOutbox(outbox);
    let offline = true;
    let stopBody: any = null;
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const path = new URL(url, "http://localhost").pathname;
      if (path.endsWith("/device-profile")) return Response.json({ ok: true, principal: "a".repeat(64) });
      if (offline) throw new TypeError("fetch failed");
      if ((init?.method ?? "GET") === "GET") return Response.json({ ok: false, error: "없음" }, { status: 404 });
      if (path.endsWith("/start")) return Response.json({ ok: true, session_id: "guest-cut-off" });
      if (path.endsWith("/stop")) stopBody = JSON.parse(String(init?.body));
      return Response.json({ ok: true, minutes: "requested" });
    });
    writeLocalNote({ info: { ...EMPTY_LOCAL_INFO }, blocks: [block("a1", "before the start")], sent: null });
    await startRecording();
    FakeRecorder.last.ondataavailable?.({ data: new Blob(["c0"]) });
    await settle();
    writeLocalNote({ ...readLocalNote()!, blocks: [block("a1", "corrected"), block("a2", "typed while cut off")] });
    offline = false;
    FakeRecorder.last.ondataavailable?.({ data: new Blob(["c1"]) });
    await settle();
    await stopRecording();
    await settle();
    assert.deepEqual(stopBody?.memo_blocks?.map((b: any) => b.text), ["corrected", "typed while cut off"]);
    assert.notEqual(stopBody.memo_blocks[0].id, "a1");
  });

  it("keeps the recording job when the server could not save the memo, and sends it again", async () => {
    const { outbox } = await import("../../lib/outbox.ts");
    const { noticeAction } = await import("./flow.ts");
    const { deviceNotices } = await import("./device-notices.ts");
    const jobs = memoryOutbox(outbox);
    jobs.set("guest-unsaved", { key: "guest-unsaved", origin: "recording", step: "stop", sid: "guest-unsaved",
      produced: 0, elapsedSec: 120, stopBody: { memo_blocks: [{ id: "b1", text: "keep me" }] }, forceShort: false,
      extraPaths: [], attachments: [], updatedAt: 1, unsentNote: { venue: "Held room" } });
    let full = true;
    const sent: any[] = [];
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      if ((init?.method ?? "GET") === "GET") return Response.json({ ok: false, error: "없음" }, { status: 404 });
      if (new URL(url, "http://localhost").pathname.endsWith("/stop")) sent.push(JSON.parse(String(init?.body)));
      return Response.json(full
        ? { ok: true, minutes: "skipped", warnings: ["disk full"], warning_fields: ["memo_blocks"] }
        : { ok: true, minutes: "requested" });
    });
    await recoverLast();
    await settle();
    assert.equal(jobs.size, 1);
    const item = deviceNotices.get().items["guest-unsaved"];
    assert.equal(item?.state.kind, "halted");
    full = false;
    await noticeAction("guest-unsaved", "retry");
    await settle();
    assert.equal(sent.at(-1).memo_blocks[0].text, "keep me");
    assert.equal(sent.at(-1).venue, "Held room");
    assert.equal(jobs.size, 0);
  });

  for (const [name, status, delay] of [["refused", 404, 0], ["slow but allowed", 200, 3000]] as const) {
    it(`stops with only what was not sent yet when the reconnect read is ${name}`, async () => {
      const { outbox } = await import("../../lib/outbox.ts");
      const { readLocalNote, writeLocalNote, EMPTY_LOCAL_INFO } = await import("../note/local-note.ts");
      const { memoLinesOn, memoRead } = await import("../note/memo-sync-fake.ts");
      const { noteInfoServers, unitsOf } = await import("../note/info-sync-fake.ts");
      memoryOutbox(outbox);
      const sid = `late-${status}`;
      const session = { session_id: sid, title: "Typed before", note_revision: "", status: "recording" } as any;
      const infos = noteInfoServers(() => unitsOf(session));
      let lines: any = [wire("a1", "before")];
      let offline = true;
      let stopBody: any = null;
      mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
        const path = new URL(url, "http://localhost").pathname;
        if (path.endsWith("/device-profile")) return Response.json({ ok: true, principal: "a".repeat(64) });
        if (offline) throw new TypeError("fetch failed");
        if ((init?.method ?? "GET") === "GET") {
          if (!url.includes("part=memo")) await settle(delay);
          if (status === 404) return Response.json({ ok: false, error: "없음" }, { status });
          return Response.json(path.endsWith("/inputs") ? { ok: true, ...memoRead(lines), ...infos.inputs(sid) }
            : { ok: true, session });
        }
        if (path.endsWith("/memo")) {
          const out = memoLinesOn(lines, JSON.parse(String(init?.body)));
          lines = out.blocks;
          return Response.json(out.data, { status: out.status });
        }
        if (path.endsWith("/start")) return Response.json({ ok: true, session_id: sid });
        if (path.endsWith("/stop")) stopBody = JSON.parse(String(init?.body));
        return Response.json({ ok: true, minutes: "requested", results: [] });
      });
      writeLocalNote({ info: { ...EMPTY_LOCAL_INFO, title: "Typed before" }, blocks: [block("a1", "before")], sent: null });
      await startRecording();
      FakeRecorder.last.ondataavailable?.({ data: new Blob(["c0"]) });
      await settle();
      writeLocalNote({ ...readLocalNote()!, blocks: [block("a1", "corrected")] });
      offline = false;
      FakeRecorder.last.ondataavailable?.({ data: new Blob(["c1"]) });
      await settle(100);
      await stopRecording();
      await settle(delay + 1500);
      assert.ok(stopBody, "no stop");
      assert.equal(stopBody.title, undefined);
      assert.equal(stopBody.venue, undefined);
      assert.deepEqual(stopBody.memo_blocks?.map((b: any) => b.text), status === 404 ? ["corrected"] : undefined);
      if (status === 200) assert.deepEqual(memoRead(lines).memo_lines.map((l) => l.value.text), ["corrected"]);
    });
  }

  type Reads = "offline" | 503 | "inputs first";
  async function cutOffRecording(reads: Reads) {
    const { outbox } = await import("../../lib/outbox.ts");
    const { readLocalNote, writeLocalNote, EMPTY_LOCAL_INFO } = await import("../note/local-note.ts");
    const jobs = memoryOutbox(outbox);
    let offline = true;
    let stopBody: any = null;
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const path = new URL(url, "http://localhost").pathname;
      if (path.endsWith("/device-profile")) return Response.json({ ok: true, principal: "a".repeat(64) });
      if (offline) throw new TypeError("fetch failed");
      if ((init?.method ?? "GET") === "GET") {
        if (reads === 503) return Response.json({ ok: false, error: "busy" }, { status: 503 });
        if (reads === "inputs first" && !path.endsWith("/inputs")) {
          await settle(50);
          return Response.json({ ok: false, error: "없음" }, { status: 404 });
        }
        throw new TypeError("fetch failed");
      }
      if (path.endsWith("/start")) return Response.json({ ok: true, session_id: "guest-flaky" });
      if (path.endsWith("/stop")) stopBody = JSON.parse(String(init?.body));
      return Response.json({ ok: true, minutes: "requested", device_receipts: { complete: false, receipts: {} } });
    });
    writeLocalNote({ info: { ...EMPTY_LOCAL_INFO }, blocks: [block("a1", "before")], sent: null });
    await startRecording();
    FakeRecorder.last.ondataavailable?.({ data: new Blob(["c0"]) });
    await settle();
    writeLocalNote({ ...readLocalNote()!, blocks: [block("a1", "corrected"), block("a2", "typed while cut off")] });
    return { jobs, reconnect: () => { offline = false; }, stopBody: () => stopBody };
  }

  for (const reads of ["offline", 503, "inputs first"] as const) {
    it(`sends the memo with the stop when the reads after a reconnect fail (${reads})`, async () => {
      const { reconnect, stopBody, jobs } = await cutOffRecording(reads);
      reconnect();
      FakeRecorder.last.ondataavailable?.({ data: new Blob(["c1"]) });
      await settle();
      const [saved] = [...jobs.values()];
      assert.deepEqual(saved.unsentNote?.memo_blocks?.map((b: any) => b.text), ["corrected", "typed while cut off"]);
      await stopRecording();
      await settle();
      assert.deepEqual(stopBody()?.memo_blocks?.map((b: any) => b.text), ["corrected", "typed while cut off"]);
      assert.deepEqual(stopBody().memo_blocks[0].replaces, { id: "a1", was: ["before"] });
      assert.deepEqual(stopBody().guest_only_fields, ["memo_blocks"]);
    });
  }

  it("marks what a corrected line replaces when the recording also stops while cut off", async () => {
    const { reconnect, stopBody } = await cutOffRecording("offline");
    const stopping = stopRecording();
    await settle();
    assert.equal(stopBody(), null);
    reconnect();
    await stopping;
    for (let i = 0; i < 40 && !stopBody(); i++) await settle(250);
    const [corrected, added] = stopBody().memo_blocks;
    assert.deepEqual([corrected.text, corrected.replaces], ["corrected", { id: "a1", was: ["before"] }]);
    assert.deepEqual([added.id, added.text, added.replaces], ["a2", "typed while cut off", undefined]);
    assert.equal(stopBody().guest_only_fields, undefined);
  });

  for (const during of ["start", "prepare"] as const) {
    it(`sends a line written while the ${during} request was on its way`, async () => {
      const { outbox } = await import("../../lib/outbox.ts");
      const { readLocalNote, writeLocalNote, EMPTY_LOCAL_INFO } = await import("../note/local-note.ts");
      const { ensurePrepared } = await import("./prepared.ts");
      const { liveStore } = await import("../../lib/live.ts");
      memoryOutbox(outbox);
      let stopBody: any = null;
      mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
        const path = new URL(url, "http://localhost").pathname;
        if (path.endsWith("/device-profile")) return Response.json({ ok: true, principal: "a".repeat(64) });
        if ((init?.method ?? "GET") === "GET") return Response.json({ ok: false, error: "없음" }, { status: 404 });
        const body = JSON.parse(typeof init?.body === "string" ? init.body : "{}");
        if (path.endsWith("/start")) {
          if (!!body.prepare === (during === "prepare")) {
            await settle(20);
            writeLocalNote({ ...readLocalNote()!, blocks: [block("a1", "before"), block("a2", "typed meanwhile")] });
          }
          return Response.json({ ok: true, session_id: `guest-during-${during}` });
        }
        if (path.endsWith("/stop")) stopBody = body;
        return Response.json({ ok: true, minutes: "requested" });
      });
      writeLocalNote({ info: { ...EMPTY_LOCAL_INFO }, blocks: [block("a1", "before")], sent: null });
      const link = liveStore.get().link;
      if (during === "prepare") {
        liveStore.set({ link: "up" });
        assert.equal(await ensurePrepared(), "guest-during-prepare");
      }
      await startRecording();
      FakeRecorder.last.ondataavailable?.({ data: new Blob(["c0"]) });
      await settle();
      await stopRecording();
      await settle();
      liveStore.set({ link });
      assert.deepEqual(stopBody?.memo_blocks?.map((b: any) => b.text), ["before", "typed meanwhile"]);
    });
  }

  for (const left of ["open", "closed", "opened again"] as const) {
    it(`sends a line corrected while cut off when the account can no longer read its note (${left})`, async () => {
      const { outbox } = await import("../../lib/outbox.ts");
      const { bindNote, noteMemo } = await import("../note/note-store.ts");
      const { memoLinesOn, memoRead } = await import("../note/memo-sync-fake.ts");
      const { noteInfoServers, unitsOf } = await import("../note/info-sync-fake.ts");
      memoryOutbox(outbox);
      const sid = `guest-demoted-${left.replace(" ", "-")}`;
      const session = { session_id: sid, title: "", note_revision: "", status: "recording" } as any;
      const infos = noteInfoServers(() => unitsOf(session));
      let server: "up" | "cut" | "refusing" = "up";
      let lines: any = [];
      let stopBody: any = null;
      mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
        const path = new URL(url, "http://localhost").pathname;
        if (path.endsWith("/device-profile")) return Response.json({ ok: true, principal: "a".repeat(64) });
        if (server === "cut") throw new TypeError("fetch failed");
        if (path.endsWith("/start")) return Response.json({ ok: true, session_id: sid });
        if (path.endsWith("/stop")) stopBody = JSON.parse(String(init?.body));
        if (path.endsWith("/memo") || path.endsWith("/inputs") || path.endsWith("/session")) {
          if (server === "refusing") return Response.json({ ok: false, error: "없음" }, { status: 404 });
          if (path.endsWith("/session")) return Response.json({ ok: true, session });
          if (path.endsWith("/inputs")) return Response.json({ ok: true, memo_blocks: lines, ...memoRead(lines), participants_text: "", ...infos.inputs(sid) });
          const out = memoLinesOn(lines, JSON.parse(String(init?.body)));
          lines = out.blocks;
          return Response.json(out.data, { status: out.status });
        }
        return Response.json({ ok: true, minutes: "requested", device_receipts: { complete: false, receipts: {} } });
      });
      await startRecording();
      FakeRecorder.last.ondataavailable?.({ data: new Blob(["c0"]) });
      await settle();
      await bindNote(session, []);
      const { id } = noteStore.get().blocks[0];
      noteMemo.updateText(id, "saved text");
      await settle();
      assert.deepEqual(memoRead(lines).memo_lines.map((l) => l.value.text), ["saved text"]);
      server = "cut";
      noteMemo.updateText(id, "corrected");
      await settle(50);
      if (left !== "open") await bindNote(null, []);
      server = "refusing";
      await settle();
      if (left === "opened again") await bindNote(session, []);
      await stopRecording();
      await settle();
      await bindNote(null, []);
      assert.deepEqual(stopBody?.memo_blocks?.map((b: any) => [b.text, b.replaces]), [["corrected", { id, was: ["saved text"] }]]);
      assert.deepEqual(stopBody.guest_only_fields, ["memo_blocks"]);
    });
  }

  it("sends the memo with the stop when the account can read the meeting but is refused the save", async () => {
    const { outbox } = await import("../../lib/outbox.ts");
    const { readLocalNote, writeLocalNote, EMPTY_LOCAL_INFO } = await import("../note/local-note.ts");
    const { memoRead } = await import("../note/memo-sync-fake.ts");
    const { noteInfoServers, unitsOf } = await import("../note/info-sync-fake.ts");
    memoryOutbox(outbox);
    const session = { session_id: "guest-refused-save", title: "", note_revision: "", status: "recording" } as any;
    const infos = noteInfoServers(() => unitsOf(session));
    let stopBody: any = null;
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const path = new URL(url, "http://localhost").pathname;
      if (path.endsWith("/device-profile")) return Response.json({ ok: true, principal: "a".repeat(64) });
      if (path.endsWith("/start")) {
        writeLocalNote({ ...readLocalNote()!, blocks: [block("a1", "before"), block("a2", "typed meanwhile")] });
        return Response.json({ ok: true, session_id: session.session_id });
      }
      if (path.endsWith("/session")) return Response.json({ ok: true, session });
      if (path.endsWith("/inputs")) return Response.json({ ok: true, ...memoRead([]), ...infos.inputs(session.session_id) });
      if (path.endsWith("/memo")) return Response.json({ ok: false, error: "없음" }, { status: 404 });
      if (path.endsWith("/stop")) stopBody = JSON.parse(String(init?.body));
      return Response.json({ ok: true, minutes: "requested", device_receipts: { complete: false, receipts: {} } });
    });
    writeLocalNote({ info: { ...EMPTY_LOCAL_INFO }, blocks: [block("a1", "before")], sent: null });
    await startRecording();
    await settle();
    FakeRecorder.last.ondataavailable?.({ data: new Blob(["c0"]) });
    await stopRecording();
    await settle();
    assert.deepEqual(stopBody?.memo_blocks?.map((b: any) => b.text), ["before", "typed meanwhile"]);
  });

  it("ends the recording instead of offering to delete it when the server refuses the cancel", async () => {
    const { outbox } = await import("../../lib/outbox.ts");
    const jobs = memoryOutbox(outbox);
    jobs.set("guest-refused", { key: "guest-refused", origin: "recording", step: "discard", sid: "guest-refused",
      produced: 0, elapsedSec: 120, stopBody: {}, forceShort: false, extraPaths: [], attachments: [], updatedAt: 1 });
    mock.method(globalThis, "fetch", async (url: string) => {
      const path = new URL(url, "http://localhost").pathname;
      paths.push(path);
      if (path.endsWith("/discard")) return Response.json({ ok: false, block: "discard-forbidden", error: "거절" }, { status: 404 });
      return Response.json({ ok: true, minutes: "requested" });
    });
    await recoverLast();
    await settle();
    assert.ok(paths.some((p) => p.endsWith("/stop")), paths.join());
    assert.equal(jobs.size, 0);
  });

  function refusedCancelJob(sid: string, stopBody = {}): any {
    return { key: sid, origin: "recording", step: "discard", sid, produced: 0, elapsedSec: 120, stopBody,
      forceShort: false, extraPaths: [], attachments: [], updatedAt: 1 };
  }

  it("asks for no minutes with the stop that follows a refused cancel, also after the window reopens", async () => {
    const { outbox } = await import("../../lib/outbox.ts");
    const jobs = memoryOutbox(outbox);
    jobs.set("guest-no-minutes", refusedCancelJob("guest-no-minutes"));
    const stops: any[] = [];
    let stopStatus = 403;
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const path = new URL(url, "http://localhost").pathname;
      if (path.endsWith("/discard")) return Response.json({ ok: false, block: "discard-forbidden", error: "거절" }, { status: 404 });
      if (!path.endsWith("/stop")) return Response.json({ ok: true });
      stops.push(JSON.parse(String(init?.body)));
      if (stopStatus !== 200) return Response.json({ ok: false, error: "synthetic" }, { status: stopStatus });
      return Response.json({ ok: true, minutes: stops.at(-1).interrupted ? "skipped" : "requested" });
    });
    await recoverLast();
    await settle();
    assert.equal(jobs.size, 1);
    stopStatus = 200;
    await recoverLast();
    await settle();
    assert.deepEqual(stops.map((body) => body.interrupted), [true, true]);
    assert.equal(jobs.size, 0);
    assert.match(flowStore.get().stateText, /회의록은 만들지 않았습니다/);
  });

  async function recordingWithSavedLine(sid: string) {
    const { outbox } = await import("../../lib/outbox.ts");
    const { bindNote, noteMemo } = await import("../note/note-store.ts");
    const { memoLinesOn, memoRead } = await import("../note/memo-sync-fake.ts");
    const { noteInfoServers, unitsOf } = await import("../note/info-sync-fake.ts");
    const jobs = memoryOutbox(outbox);
    const session = { session_id: sid, title: "", note_revision: "", status: "recording" } as any;
    const infos = noteInfoServers(() => unitsOf(session));
    const at = { server: "up" as "up" | "cut" | "refusing", stopBody: null as any, stopReply: { minutes: "skipped" } as object };
    let lines: any = [];
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const path = new URL(url, "http://localhost").pathname;
      if (path.endsWith("/device-profile")) return Response.json({ ok: true, principal: "a".repeat(64) });
      if (at.server === "cut") throw new TypeError("fetch failed");
      if (path.endsWith("/start")) return Response.json({ ok: true, session_id: sid });
      if (path.endsWith("/stop")) at.stopBody = JSON.parse(String(init?.body));
      if (path.endsWith("/discard")) return Response.json({ ok: false, block: "discard-forbidden", error: "거절" }, { status: 404 });
      if (path.endsWith("/memo") || path.endsWith("/inputs") || path.endsWith("/session")) {
        if (at.server === "refusing") return Response.json({ ok: false, error: "없음" }, { status: 404 });
        if (path.endsWith("/session")) return Response.json({ ok: true, session });
        if (path.endsWith("/inputs")) return Response.json({ ok: true, memo_blocks: lines, ...memoRead(lines), participants_text: "", ...infos.inputs(sid) });
        const out = memoLinesOn(lines, JSON.parse(String(init?.body)));
        lines = out.blocks;
        return Response.json(out.data, { status: out.status });
      }
      return Response.json({ ok: true, device_receipts: { complete: false, receipts: {} }, ...at.stopReply });
    });
    await startRecording();
    FakeRecorder.last.ondataavailable?.({ data: new Blob(["c0"]) });
    await settle();
    await bindNote(session, []);
    const { id } = noteStore.get().blocks[0];
    const write = (text: string) => noteMemo.updateText(id, text);
    write("saved text");
    await settle();
    at.server = "cut";
    return { at, id, write, jobs, close: () => bindNote(null, []) };
  }

  const until = async (done: () => unknown) => { for (let i = 0; i < 40 && !done(); i++) await settle(250); };

  for (const left of ["open", "closed"] as const) {
    it(`sends the line corrected while cut off when the cancel is refused (note ${left})`, async () => {
      const { at, id, write, close } = await recordingWithSavedLine(`guest-cancel-${left}`);
      write("corrected");
      await settle(50);
      if (left === "closed") await close();
      at.server = "refusing";
      await settle();
      await cancelRecording();
      await until(() => at.stopBody);
      await close();
      assert.deepEqual(at.stopBody?.memo_blocks?.map((b: any) => [b.text, b.replaces]), [["corrected", { id, was: ["saved text"] }]]);
      assert.equal(at.stopBody.interrupted, true);
      assert.equal(at.stopBody.guest_only_fields, undefined, "the lines are for any account, not only a guest");
    });
  }

  it("keeps the unsent line with a cancel that waits for the connection, and sends what was written after it too", async () => {
    const { at, id, write, close, jobs } = await recordingWithSavedLine("guest-cancel-waiting");
    write("corrected");
    await settle(50);
    const cancelling = cancelRecording();
    const savedLines = () => [...jobs.values()].flatMap((j) =>
      j.step === "discard" ? j.stopBody.memo_blocks ?? j.unsentNote?.memo_blocks ?? [] : []);
    await until(() => savedLines().length);
    assert.deepEqual(savedLines().map((b: any) => b.text), ["corrected"]);
    write("corrected again");
    await settle(50);
    await close();
    at.server = "refusing";
    await cancelling;
    await until(() => at.stopBody);
    assert.deepEqual(at.stopBody?.memo_blocks?.map((b: any) => [b.text, b.replaces?.id]), [["corrected again", id]]);
  });

  it("does not lead on to making minutes when an input sent after a refused cancel could not be saved", async () => {
    const { at, write, close, jobs } = await recordingWithSavedLine("member-cancel-warned");
    write("corrected");
    await settle(50);
    at.server = "up";
    const sha = createHash("sha256").update("c0").digest("hex");
    at.stopReply = { warnings: ["disk full"], warning_fields: ["memo_blocks"],
      device_receipts: { complete: true, receipts: { 0: { len: 2, sha } } } };
    await cancelRecording();
    await until(() => at.stopBody);
    await settle();
    await close();
    assert.equal(flowStore.get().recStopFixup, false);
    assert.doesNotMatch(flowStore.get().recStopLabel, /만들기/);
    const kept = [...jobs.values()];
    assert.deepEqual(kept.map((j) => [j.step, j.cancelRefused]), [["stop", true]]);
    at.stopReply = { device_receipts: (at.stopReply as any).device_receipts };
    at.stopBody = null;
    await recoverLast();
    await until(() => at.stopBody && !jobs.size);
    assert.equal(at.stopBody.interrupted, true);
    assert.equal(jobs.size, 0);
  });

  it("sends the lines a cancel saved when it is refused after the window reopens", async () => {
    const { outbox } = await import("../../lib/outbox.ts");
    const jobs = memoryOutbox(outbox);
    const held = [{ id: "a1-e", text: "corrected", replaces: { id: "a1", was: ["before"] } }];
    jobs.set("guest-reopened", { ...refusedCancelJob("guest-reopened"), unsentNote: { memo_blocks: held } });
    let stopBody: any = null;
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const path = new URL(url, "http://localhost").pathname;
      if (path.endsWith("/discard")) return Response.json({ ok: false, block: "discard-forbidden", error: "거절" }, { status: 404 });
      if (path.endsWith("/stop")) stopBody = JSON.parse(String(init?.body));
      return Response.json({ ok: true, minutes: "skipped" });
    });
    await recoverLast();
    await settle();
    assert.deepEqual(stopBody?.memo_blocks, held);
    assert.equal(stopBody.guest_only_fields, undefined);
  });

  for (const { name, fails, lineOnServer } of [
    { name: "memo", fails: "memo", lineOnServer: true },
    { name: "info", fails: "info", lineOnServer: true },
    { name: "deleted-line", fails: null, lineOnServer: false },
  ]) {
    it(`sends the memo with a guest's stop when the save after a reconnect did not store all of it (${name})`, async () => {
      const { outbox } = await import("../../lib/outbox.ts");
      const { readLocalNote, writeLocalNote, EMPTY_LOCAL_INFO } = await import("../note/local-note.ts");
      const { memoLinesOn, memoRead } = await import("../note/memo-sync-fake.ts");
      const { noteInfoServers, unitsOf } = await import("../note/info-sync-fake.ts");
      memoryOutbox(outbox);
      const session = { session_id: `guest-unstored-${name}`, title: "", note_revision: "", status: "recording" } as any;
      const infos = noteInfoServers(() => unitsOf(session));
      let offline = true;
      let lines: any = lineOnServer ? [wire("a1", "before")] : [];
      let stopBody: any = null;
      mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
        const path = new URL(url, "http://localhost").pathname;
        if (path.endsWith("/device-profile")) return Response.json({ ok: true, principal: "a".repeat(64) });
        if (offline) throw new TypeError("fetch failed");
        const body = JSON.parse(typeof init?.body === "string" ? init.body : "{}");
        if (path.endsWith("/start")) return Response.json({ ok: true, session_id: session.session_id });
        if (path.endsWith("/session")) return Response.json({ ok: true, session });
        if (path.endsWith("/inputs")) return Response.json({ ok: true, ...memoRead(lines), ...infos.inputs(session.session_id) });
        if (path.endsWith("/memo")) {
          if (fails === "memo" || (fails === "info" && body.info_cas)) return Response.json({ ok: false, error: "busy" }, { status: 503 });
          if (body.info_cas) return Response.json({ ok: true, info_results: { venue: { status: "ok" } } });
          const out = memoLinesOn(lines, body);
          lines = out.blocks;
          return Response.json(out.data, { status: out.status });
        }
        if (path.endsWith("/stop")) stopBody = body;
        return Response.json({ ok: true, minutes: "requested", device_receipts: { complete: false, receipts: {} } });
      });
      writeLocalNote({ info: { ...EMPTY_LOCAL_INFO }, blocks: [block("a1", "before")], sent: null });
      await startRecording();
      FakeRecorder.last.ondataavailable?.({ data: new Blob(["c0"]) });
      await settle();
      const note = readLocalNote()!;
      writeLocalNote({ ...note, info: { ...note.info, venue: "Example room" }, blocks: [block("a1", "corrected")] });
      offline = false;
      FakeRecorder.last.ondataavailable?.({ data: new Blob(["c1"]) });
      await settle();
      await stopRecording();
      await until(() => stopBody);
      assert.deepEqual(stopBody?.memo_blocks?.map((b: any) => b.text), ["corrected"]);
      assert.equal(stopBody.venue, fails ? "Example room" : undefined);
      assert.deepEqual([...stopBody.guest_only_fields].sort(), fails ? ["memo_blocks", "venue"] : ["memo_blocks"]);
      if (fails === "info") assert.deepEqual(memoRead(lines).memo_lines.map((l) => l.value.text), ["corrected"]);
    });
  }
});
