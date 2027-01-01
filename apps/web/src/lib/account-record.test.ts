import { beforeEach, test } from "node:test";
import assert from "node:assert/strict";
import { eraseRecordOfEndedSession } from "./account-record.ts";
import { cachedIntake, forgetIntake, refreshIntake } from "./intake.ts";

const RECORD = ["device-recording-principal", "device-recording-user", "device-recording-user-id", "device-recording-round"]
  .map((name) => "realminute:" + name).concat("realminute-intake");
const store = new Map<string, string>();
Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
  getItem: (key: string) => store.get(key) ?? null,
  setItem: (key: string, value: string) => { store.set(key, value); },
  removeItem: (key: string) => { store.delete(key); },
} });

const opened = new Set<string>();
const cacheStorage = {
  has: async (name: string) => opened.has(name),
  open: async (name: string) => { opened.add(name); },
  delete: async (name: string) => opened.delete(name),
  keys: async () => [...opened],
};
Object.defineProperty(globalThis, "caches", { configurable: true, value: cacheStorage });

type WorkerEvent = { request: { url: string; method: string; mode: string }; respondWith: (reply: Promise<unknown>) => void; waitUntil: (work: Promise<unknown>) => void };
let onFetch: (event: WorkerEvent) => void = () => {};
Object.defineProperty(globalThis, "self", { configurable: true, value: {
  location: { origin: "https://minutes.example" },
  addEventListener: (type: string, listener: typeof onFetch) => { if (type === "fetch") onFetch = listener; },
} });
const worker = "../../../../server/src/realminute/offline-worker.js";
await import(worker);

const answered = (status: number) => async () => new Response(null, { status });
const redirected = async () => ({ type: "opaqueredirect", status: 0 });
const cutOff = async () => { throw new TypeError("Synthetic cut off"); };

async function visit(path: string, check: () => Promise<unknown>, { mode = "navigate", method = "GET" } = {}): Promise<boolean> {
  const work: Promise<unknown>[] = [];
  let answeredByWorker = false;
  globalThis.fetch = (async (input: unknown, init?: RequestInit) => input !== "/api/meetings/device-profile" ? new Response("page")
    : new Headers(init?.headers).get("Accept") === "application/json" ? check() : new Response(null, { status: 403 })) as typeof fetch;
  onFetch({ request: { url: "https://minutes.example" + path, method, mode }, respondWith: (reply) => { answeredByWorker = true; work.push(reply); }, waitUntil: (each) => work.push(each) });
  await Promise.all(work);
  return answeredByWorker;
}

beforeEach(() => {
  store.clear();
  opened.clear();
  for (const key of [...RECORD, "enp-minute:edit:draft"]) store.set(key, "of the last person");
});

test("the next page forgets the account exactly when the server said nobody is signed in", async (t) => {
  t.mock.method(globalThis, "setTimeout", (run: () => void) => { queueMicrotask(run); });
  const answers = { "401": [answered(401), true], redirect: [redirected, true], "200": [answered(200), false],
    "403": [answered(403), false], "502": [answered(502), false], "cut off": [cutOff, false] } as const;
  const visits = [
    ...["/", "/meetings", "/meetings/", "/login", "/oauth2/sign_out", "/cdn-cgi/access/logout"].map((path) => [path, {}, true] as const),
    ["/oauth2/callback", {}, false] as const, ["/", { mode: "cors" }, false] as const, ["/logout", { method: "POST" }, false] as const,
  ];
  for (const [path, request, watched] of visits) for (const [name, [check, ended]] of Object.entries(answers)) {
    store.set(RECORD[0], "of the last person");
    await visit(path, check, request);
    await eraseRecordOfEndedSession();
    const label = JSON.stringify({ path, request, name });
    assert.equal(store.has(RECORD[0]), !(watched && ended), label);
    assert.equal(store.has("enp-minute:edit:draft"), true, label);
    assert.equal(opened.size, 0, label);
  }
});

test("an ended session is forgotten once, so the next sign-in keeps its own record", async () => {
  await visit("/", answered(401));
  await eraseRecordOfEndedSession();
  assert.deepEqual([...store.keys()], ["enp-minute:edit:draft"]);
  store.set(RECORD[0], "of the next person");
  await eraseRecordOfEndedSession();
  assert.equal(store.get(RECORD[0]), "of the next person");
});

test("a sign-out navigation goes to the network itself and is noted once the server has handled it", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  for (const path of ["/oauth2/sign_out", "/cdn-cgi/access/logout"]) {
    let asked = 0;
    const leaving = visit(path, async () => new Response(null, { status: ++asked < 3 ? 200 : 401 }));
    for (let turn = 0; turn < 20 && asked < 3; turn++) {
      assert.equal(opened.size, 0);
      await new Promise((resolve) => setImmediate(resolve));
      t.mock.timers.tick(500);
    }
    assert.equal(asked, 3, path);
    assert.equal(await leaving, false, path);
    assert.equal(opened.size, 1, path);
    opened.clear();
  }
});

test("a slow check of an earlier page does not end a newer sign-in", async () => {
  let release = () => {};
  const held = new Promise<void>((resolve) => { release = resolve; });
  let started = () => {};
  const asking = new Promise<void>((resolve) => { started = resolve; });
  const earlier = visit("/login", async () => { started(); await held; return new Response(null, { status: 401 }); });
  await asking;
  await visit("/", answered(200));
  release();
  await earlier;
  assert.equal(opened.size, 0);
});

test("an intake key answered after the account was forgotten is not kept", async () => {
  store.clear();
  forgetIntake();
  const key = () => Response.json({ ok: true, enabled: true, url: "https://intake.example", key: "k", expires_at: Date.now() / 1000 + 30 * 86400, record: true });
  let release = () => {};
  const held = new Promise<void>((resolve) => { release = resolve; });
  globalThis.fetch = async () => { await held; return key(); };
  const asked = refreshIntake();
  opened.add("realminute-signed-out");
  await eraseRecordOfEndedSession();
  release();
  assert.equal(await asked, null);
  assert.equal(store.has("realminute-intake"), false);
  assert.equal(cachedIntake(), null);
  globalThis.fetch = async () => key();
  assert.equal((await refreshIntake())?.key, "k", "the next answer is kept");
  assert.equal(store.has("realminute-intake"), true);
});
