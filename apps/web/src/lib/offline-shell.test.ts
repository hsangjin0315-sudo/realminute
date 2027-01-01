import { beforeEach, test } from "node:test";
import assert from "node:assert/strict";
import { config } from "./config.ts";
import { session } from "./csrf.ts";
import { noteAccount, openedAs, noteAuthorKnown, recordingGate, recordingPrincipal } from "./offline-shell.ts";
import { asProductPage } from "./product-page.ts";

const store = new Map<string, string>();
Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
  getItem: (key: string) => store.get(key) ?? null,
  setItem: (key: string, value: string) => { store.set(key, value); },
  removeItem: (key: string) => { store.delete(key); },
} });
const server = (answer: () => Response) => { globalThis.fetch = async () => answer(); };
const unreachable = () => server(() => { throw new TypeError("Synthetic offline server"); });

beforeEach(() => {
  store.clear(); config.deviceOffline = false; config.offline = false;
  asProductPage(false); config.userEmail = ""; session().userId = ""; openedAs.user = ""; openedAs.principal = undefined;
});

test("a setup without sign-in records as before", async () => {
  server(() => Response.json({ principal: "a".repeat(64) }));
  assert.equal(await recordingGate(), "ok");
  unreachable();
  assert.equal(await recordingGate(), "ok");
  config.deviceOffline = true;
  assert.equal(await recordingGate(), "ok", "its offline screen knows who it records as");
});

test("a server that answers that nobody is signed in refuses a new recording", async () => {
  store.set("realminute:device-recording-principal", "a".repeat(64));
  server(() => Response.json({ ok: false, error: "Synthetic sign-in needed" }, { status: 401 }));
  assert.equal(await recordingGate(), "signed-out");
  config.deviceOffline = true;
  assert.equal(await recordingGate(), "signed-out", "the offline screen too, once the server is back");
});

test("an offline screen with nobody signed in records a temporary one", async () => {
  unreachable();
  config.deviceOffline = true;
  assert.equal(await recordingGate(), "temporary");
  config.deviceOffline = false;
  config.offline = true;
  assert.equal(await recordingGate(), "temporary");
});

test("every page tells note authors apart by the best name it has, and says so when it has none", () => {
  const NOBODY = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855";
  for (const id of ["", "local:a"]) for (const email of ["", "a@example.com"]) for (const product of [false, true])
    for (const offline of [false, true]) for (const kept of ["", "kept"]) for (const principal of ["", NOBODY, "a".repeat(64)]) {
      store.clear();
      session().userId = id; config.userEmail = email; asProductPage(product); config.deviceOffline = offline;
      openedAs.user = kept;
      if (principal) store.set("realminute:device-recording-principal", principal);
      const label = JSON.stringify({ id, email, product, offline, kept, principal });
      const named = id || email || (offline ? kept : "");
      const personal = !product && principal !== NOBODY ? principal : "";
      assert.equal(noteAccount(), named || personal, label);
      assert.equal(noteAuthorKnown(), !!named || !!personal || (!product && !(offline && !principal)), label);
    }
});

test("a host that names accounts only by e-mail keeps them apart, offline screen included", async () => {
  asProductPage(true);
  config.userEmail = "a@example.com";
  server(() => Response.json({ principal: "a".repeat(64) }));
  assert.equal(await recordingGate(), "ok");
  server(() => Response.json({ principal: "b".repeat(64) }));
  assert.equal(await recordingGate(), "signed-out", "a page left open does not record for the next account to sign in");
  unreachable();
  config.userEmail = ""; config.deviceOffline = true;
  openedAs.user = store.get("realminute:device-recording-user")!;
  store.set("realminute:device-recording-user", "b@example.com");
  assert.equal(noteAccount(), "a@example.com", "a login in another tab does not change whose page this is");
  store.set("realminute:device-recording-user", "a@example.com");
  config.userEmail = "b@example.com"; config.deviceOffline = false;
  await recordingGate();
  assert.equal(await recordingPrincipal(), null, "the page never records as the account before it");
});

test("an offline screen that reconnects keeps the name of the account it belongs to", async () => {
  asProductPage(true); config.deviceOffline = true;
  store.set("realminute:device-recording-principal", "a".repeat(64));
  store.set("realminute:device-recording-user", "a@example.com");
  Object.assign(openedAs, { user: "a@example.com", principal: "a".repeat(64) });
  server(() => Response.json({ principal: "a".repeat(64) }));
  assert.equal(await recordingGate(), "ok");
  assert.equal(store.get("realminute:device-recording-user"), "a@example.com");
});

test("an offline screen records for nobody else once the sign-in changes in another tab", async () => {
  const [a, b] = ["a".repeat(64), "b".repeat(64)];
  for (const [opened, now] of [[null, b], [a, b], [a, null]] as const) for (const reachable of [true, false]) {
    store.clear();
    asProductPage(true); config.deviceOffline = true;
    if (now) store.set("realminute:device-recording-principal", now);
    Object.assign(openedAs, { user: opened ? "a@example.com" : "", principal: opened });
    if (reachable) server(() => now ? Response.json({ principal: now }) : Response.json({ ok: false }, { status: 401 }));
    else unreachable();
    const label = JSON.stringify({ opened, now, reachable });
    assert.equal(await recordingGate(), "signed-out", label);
    assert.equal(await recordingPrincipal(), null, label);
  }
});
