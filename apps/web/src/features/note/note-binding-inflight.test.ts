import assert from "node:assert/strict";
import { afterEach, beforeEach, it, mock } from "node:test";
import type { Session } from "../../types.ts";
import { liveStore } from "../../lib/live.ts";
import { noteInfoServers, unitsOf } from "./info-sync-fake.ts";
import type { InfoCasBody } from "./info-sync.ts";
import {
  bindNote,
  noteSettled,
  noteStore,
  refreshNoteInfo,
  retainedNotes,
  saveRetainedInfo,
} from "./note-store.ts";
import { memoRead } from "./memo-sync-fake.ts";

const keys = ["window", "localStorage", "document", "HTMLTextAreaElement", "HTMLInputElement"] as const;
const original = keys.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));

const valuesA = { title: "Demo A title", venue: "Demo A venue", agenda: "" };
const editA = { title: "Demo A edit title" };
const httpB1 = { title: "Demo B1 title", venue: "Demo B1 venue", agenda: "Demo B1 agenda" };
const httpB2 = { title: "Demo Peer B2 title", venue: "Demo Peer B2 venue", agenda: "Demo Peer B2 agenda" };
const httpB3 = { title: "Demo Peer B3 title", venue: "Demo Peer B3 venue", agenda: "Demo Peer B3 agenda" };

let timers: Map<number, () => void>;
let aPosts: { body: InfoCasBody; release: (ok: boolean) => void; released: boolean }[];
let seeds: Record<string, { title: string; venue: string; agenda: string }>;
let infos: ReturnType<typeof noteInfoServers>;
let activeSidA: string;
let failA: boolean;

function sessionFor(sid: string, values: { title: string; venue: string; agenda: string }, infoRev?: string): Session {
  return {
    session_id: sid,
    title: values.title,
    venue: values.venue,
    agenda: values.agenda,
    project: "",
    project_source: "",
    project_id: "",
    meeting_purpose: "auto",
    author_model: "spark",
    note_revision: "",
    ...(infoRev ? { info_rev: infoRev } : {}),
  } as unknown as Session;
}

beforeEach(async () => {
  timers = new Map();
  aPosts = [];
  seeds = {};
  infos = noteInfoServers((sid) => unitsOf(seeds[sid] ?? {}));
  activeSidA = "";
  failA = false;
  let next = 0;
  Object.defineProperty(globalThis, "window", {
    configurable: true,
    value: {
      setTimeout: (fn: () => void) => {
        timers.set(++next, fn);
        return next;
      },
      clearTimeout: (id: number) => {
        timers.delete(id);
      },
      addEventListener() {},
    },
  });
  const store = new Map<string, string>();
  Object.defineProperty(globalThis, "localStorage", {
    configurable: true,
    value: {
      getItem: (k: string) => (store.has(k) ? store.get(k)! : null),
      setItem: (k: string, v: string) => { store.set(k, String(v)); },
      removeItem: (k: string) => { store.delete(k); },
      get length() { return store.size; },
      key: (i: number) => [...store.keys()][i] ?? null,
    },
  });
  Object.defineProperty(globalThis, "document", {
    configurable: true,
    value: { activeElement: null, addEventListener() {} },
  });
  Object.defineProperty(globalThis, "HTMLTextAreaElement", { configurable: true, value: class {} });
  Object.defineProperty(globalThis, "HTMLInputElement", { configurable: true, value: class {} });
  mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
    const raw = String(url);
    const method = (init?.method ?? "GET").toUpperCase();
    if (method === "POST" && raw.includes("/api/meetings/memo")) {
      const body = JSON.parse(init?.body as string) as InfoCasBody;
      if (body.session_id !== activeSidA) return Response.json(infos.memo(body) ?? { ok: true });
      const entry: (typeof aPosts)[number] = { body, release: (_ok: boolean) => {}, released: false };
      aPosts.push(entry);
      return new Promise((resolve) => {
        entry.release = (ok: boolean) => {
          if (entry.released) return;
          entry.released = true;
          const allow = ok && !failA;
          resolve(allow ? Response.json(infos.memo(body)) : Response.json({ ok: false }, { status: 500 }));
        };
      });
    }
    if (method === "GET" && raw.includes("/api/meetings/inputs")) {
      const sid = new URL(raw, "http://localhost").searchParams.get("session_id") ?? "";
      return Response.json({ ok: true, memo_blocks: [], ...memoRead([]), participants_text: "", ...infos.inputs(sid) });
    }
    return Response.json({ ok: true });
  });
  liveStore.set({ link: "up" });
  await bindNote(null, []);
});

afterEach(async () => {
  for (const entry of aPosts) entry.release(true);
  for (let n = 0; n < 80; n++) await Promise.resolve();
  try {
    await bindNote(null, []);
  } catch {}
  mock.restoreAll();
  keys.forEach((key, index) => {
    const descriptor = original[index];
    if (descriptor) Object.defineProperty(globalThis, key, descriptor);
    else Reflect.deleteProperty(globalThis, key);
  });
});

async function openB(sidB: string): Promise<void> {
  await bindNote(sessionFor(sidB, httpB1), []);
  assert.equal(noteStore.get().loaded, true);
  assert.equal(noteStore.get().info.title, httpB1.title);
}

async function peerChangesB(sidB: string, values: { title: string; venue: string; agenda: string }): Promise<void> {
  const server = infos.of(sidB);
  server.outside("title", values.title);
  server.outside("venue", values.venue);
  server.outside("agenda", values.agenda);
  refreshNoteInfo(sidB);
  for (let n = 0; n < 120; n++) await Promise.resolve();
}

function visible3(): { title: string; venue: string; agenda: string } {
  const info = noteStore.get().info;
  return { title: info.title, venue: info.venue, agenda: info.agenda };
}

it("follows the server's newer B values after an older A save that was still in flight finishes", async () => {
  const sidA = "demo-past-a1";
  const sidB = "demo-past-b1";
  activeSidA = sidA;
  seeds = { [sidA]: valuesA, [sidB]: httpB1 };
  await bindNote(sessionFor(sidA, valuesA), []);
  const saveP = saveRetainedInfo(sidA, { title: editA.title });
  for (let n = 0; n < 20; n++) await Promise.resolve();
  assert.equal(aPosts.length, 1);
  await bindNote(sessionFor(sidB, httpB1), []);
  assert.equal(noteStore.get().sid, sidB, "B opens without waiting for A's save in flight");
  aPosts[0].release(true);
  await saveP;
  await noteSettled(sidA);
  assert.equal(noteStore.get().sid, sidB);
  assert.equal(infos.of(sidA).units.title, editA.title, "A's save reached its own meeting");
  assert.deepEqual(visible3(), httpB1);
  await peerChangesB(sidB, httpB2);
  assert.deepEqual(visible3(), httpB2);
  await peerChangesB(sidB, httpB3);
  assert.deepEqual(visible3(), httpB3);
  assert.deepEqual(retainedNotes(sidB), [], "taking the server's values keeps nothing for a restore offer");
  assert.deepEqual(infos.posts.filter((post) => post.session_id === sidB), [], "nothing is written into B");
});

it("does not carry a same-binding A failure into the next binding baseline", async () => {
  const sidA = "demo-past-a2";
  const sidB = "demo-past-b2";
  activeSidA = sidA;
  seeds = { [sidA]: valuesA, [sidB]: httpB1 };
  failA = true;
  await bindNote(sessionFor(sidA, valuesA), []);
  const saveP = saveRetainedInfo(sidA, { title: editA.title });
  for (let n = 0; n < 20; n++) await Promise.resolve();
  assert.equal(aPosts.length, 1);
  aPosts[0].release(false);
  assert.equal(await saveP, false);
  assert.match(noteStore.get().infoMsg, /저장하지 못했습니다/);
  await openB(sidB);
  assert.equal(aPosts.length, 2, "leaving A sends its waiting retry at once");
  aPosts[1].release(false);
  assert.doesNotMatch(noteStore.get().infoMsg, /저장하지 못했습니다/, "A's failure notice does not follow the note to B");
  await peerChangesB(sidB, httpB2);
  assert.deepEqual(visible3(), httpB2);
  await peerChangesB(sidB, httpB3);
  assert.deepEqual(visible3(), httpB3);
  assert.deepEqual(retainedNotes(sidB), []);
  refreshNoteInfo(sidB);
  for (let n = 0; n < 40; n++) await Promise.resolve();
  assert.deepEqual(visible3(), httpB3);
  assert.equal(retainedNotes(sidA).some((entry) => entry.changes?.title === editA.title), true, "A's failed edit stays kept for A");
});
