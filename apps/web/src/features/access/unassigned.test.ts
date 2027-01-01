import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { afterEach, beforeEach, describe, it, mock } from "node:test";
import { config } from "../../lib/config.ts";
import { session } from "../../lib/csrf.ts";
import { outbox, type OutChunk, type OutJob } from "../../lib/outbox.ts";
import { deviceNotices } from "../new/device-notices.ts";
import { fakeWebLocks } from "../new/fake-web-locks.ts";
import { showOthers } from "../new/flow.ts";
import { EMPTY_LOCAL_INFO } from "../note/local-note.ts";
import { auditLine } from "./access-labels.ts";
import { deviceIntakes, receiveTemporary } from "./unassigned.ts";

const KEY = "0".repeat(31) + "1";
const TYPED = "typed-name@example.com";
const NOTE = `ax-meetings-local-note:temp:${KEY}`;
const sha = (text: string) => createHash("sha256").update(text).digest("hex");
const sid = "20261220_100000_unassigned";

const job = (over: Partial<OutJob> = {}): OutJob => ({
  key: KEY, origin: "recording", sid: null, step: "chunks", produced: 3, elapsedSec: 60, forceShort: false, extraPaths: [],
  stopBody: { title: "Synthetic title", audience: "internal", memo_blocks: [{ id: "L2", text: "later line" }] },
  devicePrincipal: `temp:${TYPED}`, updatedAt: 1, noteKey: "local",
  deviceStart: {
    device_recording_key: KEY, device_principal: `temp:${TYPED}`, mime_type: "audio/webm", time_zone: "Asia/Seoul",
    recording_started_at: "2026-12-20T10:00:00+09:00", meeting_date: "2026-12-20", speech_language: "en", venue: "Room 1",
    memo_blocks: [{ id: "L1", text: "first line" }],
  },
  attachments: [{ id: "f1", name: "plan.txt", blob: new Blob(["synthetic file"]), attachmentId: "" }],
  ...over,
});

let jobs: Map<string, OutJob>;
let chunks: OutChunk[];
let storage: Map<string, string>;
let locks: ReturnType<typeof fakeWebLocks>;
let server: { chunks: Map<number, string>; files: Set<string>; complete: boolean; stops: Record<string, unknown>[] };
let sent: { path: string; text: string }[];
let answer: (path: string, reply: () => Response) => Response;
const descriptors = (["navigator", "localStorage", "window"] as const).map((key) => [key, Object.getOwnPropertyDescriptor(globalThis, key)] as const);

const receipts = () => Object.fromEntries([...server.chunks].map(([seq, text]) => [seq, { len: text.length, sha: sha(text) }]));
const count = (path: string) => sent.filter((s) => s.path.endsWith(path)).length;
const untouched = () => assert.deepEqual([jobs.has(KEY), chunks.length], [true, 3], "the original stays on the device");

beforeEach(() => {
  jobs = new Map([[KEY, job()]]);
  chunks = ["one", "two", "three"].map((text, seq) => ({ sid: KEY, seq, blob: new Blob([text]) }));
  storage = new Map();
  locks = fakeWebLocks();
  server = { chunks: new Map(), files: new Set(), complete: false, stops: [] };
  sent = [];
  answer = (_path, reply) => reply();
  config.userEmail = "admin@example.com";
  const values = {
    navigator: { onLine: true, locks: locks.locks },
    window: { setTimeout, clearTimeout, addEventListener() {}, removeEventListener() {} },
    localStorage: {
      getItem: (k: string) => storage.get(k) ?? null, setItem: (k: string, v: string) => { storage.set(k, v); },
      removeItem: (k: string) => { storage.delete(k); }, get length() { return storage.size; }, key: (i: number) => [...storage.keys()][i] ?? null,
    },
  };
  for (const [key, value] of Object.entries(values)) Object.defineProperty(globalThis, key, { configurable: true, value });
  mock.method(outbox, "ok", async () => true);
  mock.method(outbox, "jobs", async () => [...jobs.values()].filter((j) => !j.devicePrincipal?.startsWith("temp:")));
  mock.method(outbox, "others", async () => [...jobs.values()].filter((j) => j.devicePrincipal?.startsWith("temp:")));
  mock.method(outbox, "readJob", async (key: string) => jobs.has(key) ? { kind: "updated", job: structuredClone(jobs.get(key)) } : { kind: "missing" });
  mock.method(outbox, "updateJob", async (key: string, change: (j: OutJob) => void) => { change(jobs.get(key)!); return { kind: "updated", job: jobs.get(key) }; });
  mock.method(outbox, "chunkInventory", async () => [...chunks]);
  mock.method(outbox, "clearRecording", async (key: string) => { jobs.delete(key); chunks = []; return true; });
  mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
    const u = new URL(url, "http://localhost");
    if (!u.pathname.includes("/unassigned")) return Response.json({ ok: true });
    const text = init?.body instanceof Blob ? await init.body.text() : String(init?.body ?? "");
    sent.push({ path: u.pathname, text: u.search + text });
    return answer(u.pathname, () => {
      if (u.pathname.endsWith("/chunk")) server.chunks.set(Number(u.searchParams.get("seq")), text);
      if (u.pathname.endsWith("/attachment")) server.files.add(sha(text));
      if (u.pathname.endsWith("/stop")) { server.stops.push(JSON.parse(text)); server.complete = true; }
      return Response.json({ ok: true, session_id: sid, receipts: receipts(), complete: server.complete, attachments: [...server.files] });
    });
  });
});

afterEach(() => {
  mock.restoreAll();
  config.userEmail = "";
  session().userId = "";
  deviceNotices.set({ items: {}, leftNotes: [], claims: [], others: false });
  for (const [key, descriptor] of descriptors) {
    if (descriptor) Object.defineProperty(globalThis, key, descriptor);
    else Reflect.deleteProperty(globalThis, key);
  }
});

describe("taking in a temporary recording from the device that holds it", () => {
  it("lists only the time and the state, and signing in sends nothing", async () => {
    jobs.set("mine", job({ key: "mine", devicePrincipal: "a".repeat(64) }));
    jobs.set("cancelled", job({ key: "cancelled", step: "discard" }));
    jobs.set("own", job({ key: "own", devicePrincipal: "temp:Admin@example.com" }));
    await showOthers();
    assert.deepEqual(await deviceIntakes(), [{ key: KEY, recordedAt: "2026-12-20T10:00:00+09:00", started: false }]);
    jobs.get("own")!.claimDeclined = true;
    assert.deepEqual((await deviceIntakes()).map((x) => x.key), [KEY, "own"]);
    assert.deepEqual(sent, []);
  });

  it("sends every part and input once, and clears the device only then", async () => {
    await receiveTemporary(KEY);
    assert.deepEqual([...server.chunks.values()], ["one", "two", "three"]);
    assert.deepEqual([count("/start"), count("/chunk"), count("/attachment"), count("/stop")], [1, 3, 1, 1]);
    const [stop] = server.stops;
    assert.deepEqual(stop.memo_blocks, [{ id: "L1", text: "first line" }, { id: "L2", text: "later line" }]);
    assert.deepEqual([stop.title, stop.venue, stop.speech_language, stop.meeting_date, stop.audience], ["Synthetic title", "Room 1", "en", "2026-12-20", "internal"]);
    assert.deepEqual([stop.duration_seconds, stop.chunk_total, stop.chunk_produced, stop.attachments], [60, 3, 3, [sha("synthetic file")]]);
    assert.equal(sent.some((s) => s.text.includes("typed-name")), false, "the typed name never leaves the device");
    assert.deepEqual([jobs.size, chunks.length], [0, 0]);
  });

  it("carries on after an interruption and sends only what is missing", async () => {
    answer = (path, reply) => { if (path.endsWith("/chunk") && server.chunks.size === 1) throw new TypeError("offline"); return reply(); };
    await assert.rejects(receiveTemporary(KEY));
    untouched();
    assert.deepEqual((await deviceIntakes()).map((x) => x.started), [true]);
    answer = (_path, reply) => reply();
    sent = [];
    await receiveTemporary(KEY);
    assert.deepEqual([count("/chunk"), count("/attachment"), server.stops.length, jobs.size], [2, 1, 1, 0]);
  });

  it("does not finish twice when the last answer was lost", async () => {
    answer = (path, reply) => { const done = reply(); if (path.endsWith("/stop")) throw new TypeError("lost"); return done; };
    await assert.rejects(receiveTemporary(KEY));
    untouched();
    answer = (_path, reply) => reply();
    await receiveTemporary(KEY);
    assert.deepEqual([server.stops.length, count("/attachment"), jobs.size], [1, 1, 0]);
  });

  it("keeps the original when the server holds other bytes or refuses", async () => {
    answer = (path, reply) => { if (path.endsWith("/stop")) server.chunks.set(1, "bad"); return reply(); };
    await assert.rejects(receiveTemporary(KEY));
    untouched();
    answer = () => Response.json({ ok: false, error: "refused", block: "device-claimed" }, { status: 409 });
    delete jobs.get(KEY)!.unfinishedIntakeSid;
    await assert.rejects(receiveTemporary(KEY), /refused/);
    untouched();
    assert.equal(jobs.get(KEY)!.unfinishedIntakeSid, undefined, "its recorder can still say it is theirs");
  });

  it("keeps the device recording when the server cannot read its intake state", async () => {
    answer = () => Response.json({ ok: false, error: "unreadable", block: "intake-damaged" }, { status: 409 });
    for (const begun of [undefined, sid]) {
      jobs.get(KEY)!.unfinishedIntakeSid = begun;
      await assert.rejects(receiveTemporary(KEY), /unreadable/);
      untouched();
    }
    assert.deepEqual([count("/start"), count("/chunk"), count("/attachment"), count("/stop")], [2, 0, 0, 0]);
  });

  it("starts nothing when a part is missing, storage cannot be read or another window holds it", async () => {
    const all = chunks;
    for (const kept of [all.slice(0, 2), [all[0], all[2]], [], undefined]) {
      mock.method(outbox, "chunkInventory", async () => kept);
      await assert.rejects(receiveTemporary(KEY));
    }
    mock.method(outbox, "chunkInventory", async () => all);
    locks.elsewhere.add(`enp-outbox:${KEY}`);
    await assert.rejects(receiveTemporary(KEY));
    assert.deepEqual(sent, []);
    untouched();
  });

  it("takes the words of a recording whose window closed before it was finished", async () => {
    jobs.set(KEY, job({ step: "recording", stopBody: {}, attachments: [], produced: 2 }));
    storage.set(NOTE, JSON.stringify({ v: 1, info: { ...EMPTY_LOCAL_INFO, title: "typed while recording" }, blocks: [], sent: null }));
    await receiveTemporary(KEY);
    assert.deepEqual([server.stops[0].title, server.stops[0].interrupted, server.stops[0].chunk_total], ["typed while recording", true, 3]);
    assert.equal(storage.has(NOTE), false);
  });
});

describe("what other accounts see of a temporary recording", () => {
  const write = () => storage.set(NOTE, JSON.stringify({ v: 1, info: { ...EMPTY_LOCAL_INFO, title: "private words" }, blocks: [], sent: null }));

  it("shows its words only to the account that was typed", async () => {
    write();
    for (const claimDeclined of [undefined, true]) {
      jobs.get(KEY)!.claimDeclined = claimDeclined;
      config.userEmail = "admin@example.com";
      await showOthers();
      assert.deepEqual(deviceNotices.get().leftNotes, []);
      config.userEmail = TYPED;
      await showOthers();
      assert.equal(deviceNotices.get().leftNotes.length, 1);
    }
  });

  it("asks nobody whether it is theirs once an administrator has begun to take it in", async () => {
    config.userEmail = TYPED;
    await showOthers();
    assert.equal(deviceNotices.get().claims.length, 1);
    jobs.get(KEY)!.unfinishedIntakeSid = sid;
    await showOthers();
    assert.deepEqual(deviceNotices.get().claims, []);
  });
});

it("names each step in the permission record without calling the recording deleted", () => {
  const names = { readable: new Map(), allRows: new Map(), people: new Map([["u1", "Synthetic Person"]]), projects: new Map() };
  const line = auditLine({ action: "unassigned/assign", session_id: sid, subject: { user: "u1" } }, names, false);
  assert.deepEqual([line.action, line.target, line.detail], ["녹음 주인 지정", "관리자가 접수한 임시 녹음", ["Synthetic Person"]]);
  assert.equal(auditLine({ action: "unassigned/start", session_id: sid }, names, false).action, "임시 녹음 접수 시작");
  assert.equal(auditLine({ action: "unassigned/stop", session_id: sid }, names, false).action, "임시 녹음 접수 완료");
});
