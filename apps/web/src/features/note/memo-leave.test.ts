import assert from "node:assert/strict";
import { after, before, beforeEach, describe, it } from "node:test";
import type { Session } from "../../types.ts";
import { noteInfoServers } from "./info-sync-fake.ts";
import { memoLinesOn, memoRead, type WireLine } from "./memo-sync-fake.ts";

class Socket {
  static OPEN = 1;
  static CONNECTING = 0;
  static current: Socket;
  readyState = 1;
  onopen: (() => void) | null = null;
  onmessage: ((event: { data: string }) => void) | null = null;
  constructor() { Socket.current = this; }
  send() {}
}

type Unload = { preventDefault(): void; returnValue?: unknown };
const storage = new Map<string, string>();
const listeners = new Map<string, ((event: unknown) => void)[]>();
const timers = new Map<number, () => void>();
let timer = 0;
let seq = 0;
let sid = "";
let memo: WireLine[];
let serverUp = true;
const infos = noteInfoServers();
let notes: typeof import("./note-store.ts");
let csrf: typeof import("../../lib/csrf.ts");

const tick = () => new Promise<void>((done) => setImmediate(done));
async function flush(rounds = 4) {
  for (let i = 0; i < rounds; i++) {
    const pending = [...timers.values()];
    timers.clear();
    for (const fn of pending) fn();
    await tick();
    await tick();
  }
}
const line = (id: string, text: string): WireLine => ({ id, text, clock_ts: "2026-11-12T00:00:00.000Z", audio_sec: 1, source: "recording", updated_ts: null });
const meeting = () => ({ session_id: sid, title: "Example memo meeting", status: "completed", note_revision: "r1" }) as Session;

const bind = async () => { await notes.bindNote(meeting(), []); await flush(); };
const leaveMeeting = () => notes.bindNote(null, []);
const offered = () => notes.retainedNotes(sid).filter((n) => n.kind === "memo").flatMap((n) => n.blocks.map((b) => b.text));
function closingWindowWarns(): boolean {
  let warned = false;
  const event: Unload = { preventDefault() { warned = true; } };
  for (const fn of listeners.get("beforeunload") ?? []) fn(event);
  return warned;
}

before(async () => {
  for (const [key, value] of Object.entries({
    window: {
      location: { origin: "https://realminute.example" },
      setTimeout: (fn: () => void) => { timers.set(++timer, fn); return timer; },
      clearTimeout: (id: number) => { timers.delete(id); },
      setInterval: () => 0, clearInterval() {},
      addEventListener: (type: string, fn: (event: unknown) => void) => { listeners.set(type, [...listeners.get(type) ?? [], fn]); },
      removeEventListener() {}, dispatchEvent: () => true,
    },
    document: { hidden: false, activeElement: null, getElementById: () => null, addEventListener() {}, querySelector: () => null },
    location: { protocol: "https:", host: "realminute.example", hash: "" },
    history: { replaceState() {} },
    sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    localStorage: {
      getItem: (k: string) => storage.get(k) ?? null, setItem: (k: string, v: string) => { storage.set(k, v); },
      removeItem: (k: string) => { storage.delete(k); }, get length() { return storage.size; }, key: (i: number) => [...storage.keys()][i] ?? null,
    },
    WebSocket: Socket, HTMLTextAreaElement: class {}, HTMLInputElement: class {},
    fetch: async (url: string, init?: RequestInit) => {
      const u = new URL(url, "https://realminute.example");
      const body = init?.body ? JSON.parse(String(init.body)) : {};
      if (u.pathname.endsWith("/inputs")) return Response.json({ ok: true, memo_blocks: memo, ...memoRead(memo), ...infos.inputs(sid) });
      if (u.pathname.endsWith("/memo")) {
        if (!serverUp) throw new TypeError("offline");
        const out = memoLinesOn(memo, body);
        memo = out.blocks;
        return Response.json(out.data, { status: out.status });
      }
      return Response.json({ ok: true }, { status: 404 });
    },
  })) Object.defineProperty(globalThis, key, { configurable: true, writable: true, value });
  csrf = await import("../../lib/csrf.ts");
  notes = await import("./note-store.ts");
  (await import("../../init.ts")).initApp();
  (await import("../../lib/live.ts")).startLive();
  Socket.current.onopen?.();
});

after(leaveMeeting);

beforeEach(async () => {
  await leaveMeeting();
  csrf.session().userId = "demo-a";
  sid = `example-leave-${++seq}`;
  memo = [line("b1", "First example line")];
  serverUp = true;
  timers.clear();
});

describe("a memo line the server never took", () => {
  it("is offered with its newest words when an unanswered line was typed again", async () => {
    storage.set("ax-meetings-draft", JSON.stringify({ memoRecovery: [{ sid, account: "demo-a", lines: [{ id: "b1", text: "Older example words" }] }] }));
    storage.set(`rmh:memo-kept:${sid}:demo-a`, JSON.stringify([{ id: "b1", text: "Newest example words" }]));

    await bind();

    assert.deepEqual(offered(), ["Newest example words"]);
    assert.match(storage.get("ax-meetings-draft") ?? "", /Newest example words/);
  });

  it("stays on the device after leaving the meeting for the account that typed it and no other", async () => {
    await bind();
    serverUp = false;
    notes.noteMemo.updateText("b1", "Typed before signing out");
    await flush();
    assert.equal(notes.noteUnsaved().memo, true, "the open meeting holds the sign-out");
    await leaveMeeting();

    serverUp = true;
    csrf.session().userId = "demo-b";
    await bind();
    assert.deepEqual(offered(), []);
    assert.deepEqual(notes.noteStore.get().blocks.map((b) => b.text), ["First example line"]);
    await leaveMeeting();

    csrf.session().userId = "demo-a";
    await bind();
    assert.deepEqual(offered(), ["Typed before signing out"]);
  });
});

describe("closing the window", () => {
  it("warns while a memo line is unsaved, with no recording started", async () => {
    await bind();
    assert.equal(closingWindowWarns(), false);
    serverUp = false;
    notes.noteMemo.updateText("b1", "Not on the server yet");
    await flush();

    assert.equal(closingWindowWarns(), true);

    serverUp = true;
    await flush(8);
    notes.noteMemo.updateText("b1", "Not on the server yet, then saved");
    await flush(8);
    assert.equal(closingWindowWarns(), false);
  });

  it("leaves the question to the desktop app, which always asks and cannot answer a second one", async () => {
    const browser = Object.getOwnPropertyDescriptor(globalThis, "navigator")!;
    Object.defineProperty(globalThis, "navigator", { configurable: true, value: { userAgent: "Mozilla/5.0 Chrome/144.0.0.0 Electron/45.4.1 Safari/537.36" } });
    try {
      await bind();
      serverUp = false;
      notes.noteMemo.updateText("b1", "Not on the server yet");
      await flush();
      assert.equal(notes.noteUnsaved().memo, true);
      assert.equal(closingWindowWarns(), false);
    } finally {
      Object.defineProperty(globalThis, "navigator", browser);
    }
  });

  it("warns while a recording's memo could not be stored on the device", async () => {
    const setItem = localStorage.setItem;
    localStorage.setItem = () => { throw new Error("Synthetic quota"); };
    try {
      (await import("./local-note.ts")).writeLocalNote({ info: (await import("./local-note.ts")).EMPTY_LOCAL_INFO, blocks: [{ id: "l1", text: "Held only by the page", clockTs: null, audioSec: null, source: null, updatedTs: null }], sent: null });

      assert.equal(closingWindowWarns(), true);
    } finally {
      localStorage.setItem = setItem;
      (await import("./local-note.ts")).clearLocalNote();
    }
  });
});
