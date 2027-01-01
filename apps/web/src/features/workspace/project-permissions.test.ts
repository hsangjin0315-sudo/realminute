import { afterEach, mock, test } from "node:test";
import assert from "node:assert/strict";
import { answerConfirms } from "../../lib/confirm-fake.ts";
import { closeHandover, handOver, handoverStore, offerHandover } from "../new/handover.ts";
import { projectCodec } from "../note/note-store.ts";
import { optionsStore } from "../note/options.ts";
import { reflectWiki } from "./reflect-wiki.ts";
import { liveStore, startLive } from "../../lib/live.ts";
import { __editTest, editOp, editStore } from "./edit-store.ts";
import { wsStore } from "./workspace-store.ts";

const initial = structuredClone(wsStore().get());

afterEach(() => {
  mock.restoreAll();
  wsStore().set(structuredClone(initial));
  optionsStore.set({ projectOptions: [], projectLoadError: "", access: false });
  closeHandover();
});

const stored = { project: "Demo project", project_source: "fixed", project_id: "gone" };

test("with permissions on, a project missing from the list is saved back as that project", () => {
  optionsStore.set({ access: true });
  const codec = projectCodec(() => []);
  assert.deepEqual(codec.toWire(codec.fromWire(stored)), stored);
});

test("with permissions off, a project missing from the list reads as free text, as before", () => {
  const codec = projectCodec(() => [{ id: "p1", label: "Other" }]);
  assert.deepEqual(codec.toWire(codec.fromWire(stored)), { project: "Demo project", project_source: "etc", project_id: "" });
});

test("a meeting read before the project list arrives keeps its project", () => {
  const codec = projectCodec(() => []);
  assert.deepEqual(codec.toWire(codec.fromWire(stored)), stored);
});

function posts() {
  const sent: string[] = [];
  mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
    if (init?.method === "POST") sent.push(new URL(String(url), "http://localhost").pathname);
    return Response.json({ ok: false, error: "stop here" }, { status: 500 });
  });
  return sent;
}

for (const [agreed, expected] of [[false, []], [true, ["/api/meetings/wiki/request"]]] as const) {
  test(`with permissions on, the wiki button asks first and ${agreed ? "sends" : "sends nothing"}`, async () => {
    optionsStore.set({ access: true });
    wsStore().set({ sid: "meeting-a", currentVersion: 1 } as never);
    const sent = posts();
    const asked: string[] = [];
    const stop = answerConfirms((ask) => { asked.push(ask.description); return agreed; });
    await reflectWiki();
    stop();
    assert.deepEqual(asked, ["위키에 반영하면 모두가 볼 수 있게 됩니다."]);
    assert.deepEqual(sent, expected);
  });
}

test("with permissions on, saving minutes that were published asks before sending them again", async () => {
  const saved = new Map(["window", "document", "localStorage", "WebSocket", "location"].map(
    (key) => [key, Object.getOwnPropertyDescriptor(globalThis, key)] as const));
  const globals = globalThis as unknown as Record<string, unknown>;
  globals.window = { setTimeout: () => 0, clearTimeout: () => {}, addEventListener: () => {}, requestAnimationFrame: () => 1 };
  globals.document = { getElementById: () => null, addEventListener: () => {} };
  globals.localStorage = { length: 0, key: () => null, getItem: () => null, setItem: () => {}, removeItem: () => {} };
  globals.WebSocket = class { static OPEN = 1; static CONNECTING = 0; readyState = 1; send() {} };
  globals.location = { protocol: "http:", host: "localhost" };
  const sent: string[] = [];
  mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
    const path = new URL(String(url), "http://localhost").pathname;
    if (init?.method === "POST") sent.push(path);
    if (path.endsWith("/minutes/edit")) {
      return Response.json({ ok: true, version: 2, base_version: 1, hwpx: [], wiki_reflected_version: 1 });
    }
    return Response.json({ ok: true, minutes: "Demo minutes", version: 1, html: "", errors: [], renders: [] });
  });
  const asked: string[] = [];
  const stop = answerConfirms((ask) => { asked.push(ask.description); return false; });
  try {
    startLive();
    __editTest.reset();
    liveStore.set({ link: "up" } as never);
    optionsStore.set({ access: true });
    wsStore().set({ sid: "meeting-a", currentMinutesRaw: "Demo minutes", currentVersion: 1 } as never);
    await editOp().start();
    __editTest.handle({ t: "edit.state", sid: "meeting-a", base: 1, seed: true, updates: [], seq: 0,
      join: __editTest.admission().join, room: "room" });
    editStore().set({ text: "Demo minutes, edited" });
    await editOp().backfill();
    for (let i = 0; i < 20; i++) await new Promise<void>((resolve) => setImmediate(resolve));
    assert.ok(sent.includes("/api/meetings/minutes/edit"), sent.join());
    assert.deepEqual(asked, ["위키에 반영하면 모두가 볼 수 있게 됩니다."]);
    assert.ok(!sent.includes("/api/meetings/wiki/request"), sent.join());
  } finally {
    stop();
    __editTest.reset();
    for (const [key, descriptor] of saved) {
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else delete globals[key];
    }
  }
});

test("a guest's chosen account is sent once and the question closes", async () => {
  const bodies: unknown[] = [];
  mock.method(globalThis, "fetch", async (_url: string, init?: RequestInit) => {
    bodies.push(JSON.parse(String(init?.body)));
    return Response.json({ ok: true });
  });
  offerHandover("meeting-a", [{ id: "minho@example.com", name: "Minho" }]);
  await handOver("minho@example.com");
  assert.deepEqual(bodies, [{ session_id: "meeting-a", account: "minho@example.com" }]);
  assert.equal(handoverStore.get().sid, "");
});

test("leaving a guest recording to administrators sends nothing", async () => {
  const fetched = mock.method(globalThis, "fetch", async () => Response.json({ ok: true }));
  offerHandover("meeting-a", [{ id: "minho@example.com", name: "Minho" }]);
  await handOver("");
  assert.equal(fetched.mock.callCount(), 0);
  assert.equal(handoverStore.get().sid, "");
});
