import { beforeEach, test } from "node:test";
import assert from "node:assert/strict";
import { config } from "./config.ts";
import { session, setPageAccount } from "./csrf.ts";
import { logoutHandler } from "./logout.ts";
import { resetNativeBridgeForTest } from "./native-bridge.ts";
import { forgetRecordingAccount, prepareOfflineShell, recordingGate } from "./offline-shell.ts";

const USER = "realminute:device-recording-user";
const PRINCIPAL = "realminute:device-recording-principal";
const store = new Map<string, string>();
let stuck = false;
const stored = () => { if (stuck) throw new Error("storage refused"); };
Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
  getItem: (key: string) => store.get(key) ?? null,
  setItem: (key: string, value: string) => { stored(); store.set(key, value); },
  removeItem: (key: string) => { stored(); store.delete(key); },
} });

const origin = "https://meetings.example";
let actions: string[] = [];
let profile = () => Response.json({ principal: "a".repeat(64) });
let duringAssets = () => {};

beforeEach(() => {
  const listeners = new Set<(event: Event) => void>();
  Object.defineProperty(globalThis, "window", { configurable: true, value: {
    location: { origin },
    addEventListener: (_: string, listener: (event: Event) => void) => listeners.add(listener),
    removeEventListener: (_: string, listener: (event: Event) => void) => listeners.delete(listener),
    webkit: { messageHandlers: { realminuteNative: { postMessage(body: Record<string, any>) {
      if (body.action !== "getCapabilities") actions.push(body.action);
      queueMicrotask(() => {
        for (const listener of listeners) listener({ detail: {
          id: body.id, payload: { ok: true, features: ["offlineStart"], serverOrigin: origin },
        } } as unknown as Event);
      });
    } } } },
  } });
  Object.defineProperty(globalThis, "document", { configurable: true, value: {
    querySelector: (selector: string) => selector.startsWith("script")
      ? { src: `${origin}/static/app/meetings-app.js` } : { href: `${origin}/static/app/meetings-app.css` },
  } });
  resetNativeBridgeForTest();
  setPageAccount("confirmed");
  actions = []; stuck = false; duringAssets = () => {};
  profile = () => Response.json({ principal: "a".repeat(64) });
  store.clear(); store.set(PRINCIPAL, "a".repeat(64)); store.set(USER, "a@example.com");
  config.features = [...config.features, "accounts"]; config.userEmail = "b@example.com"; session().userId = "b@example.com";
  globalThis.fetch = async (input) => {
    if (String(input).includes("device-profile")) return profile();
    duringAssets();
    return new Response("const x = 1;");
  };
});

const saved = () => actions.includes("saveOfflineShell");

const confirmB = async () => {
  profile = () => Response.json({ principal: "b".repeat(64) });
  await recordingGate();
  assert.equal(store.get(PRINCIPAL), "b".repeat(64));
};

test("a kept record of the previous account does not allow the screen when the server cannot confirm", async () => {
  profile = () => new Response("", { status: 503 });
  store.set(USER, "");
  await prepareOfflineShell();
  assert.deepEqual(actions, []);
});

test("an ended session withholds the screen", async () => {
  profile = () => new Response("{}", { status: 401 });
  await prepareOfflineShell();
  assert.deepEqual(actions, ["withholdOfflineShell"]);
});

test("a confirmed account that storage did not take does not allow the screen", async () => {
  profile = () => Response.json({ principal: "b".repeat(64) });
  stuck = true;
  await prepareOfflineShell();
  assert.equal(store.get(USER), "a@example.com");
  assert.ok(!saved());
});

test("logout tells the app before its first request and stops a screen still being prepared", async () => {
  await confirmB();
  const request = logoutHandler({
    work: () => ({ recording: false, pending: false }),
    warn: () => {},
    cover: () => {},
    safeToLeave: async () => { actions.push("slow step"); return true; },
    send: () => {},
  });
  let leaving: Promise<void> | undefined;
  duringAssets = () => { leaving ??= request(); };
  await prepareOfflineShell();
  await leaving;
  assert.deepEqual(actions, ["withholdOfflineShell", "slow step"]);
});

test("a verified record that matches is handed to the app, and forgetting it withholds even if the erase fails", async () => {
  await confirmB();
  await prepareOfflineShell();
  assert.ok(saved());
  stuck = true;
  await forgetRecordingAccount();
  assert.equal(store.get(PRINCIPAL), "b".repeat(64));
  assert.equal(actions.at(-1), "withholdOfflineShell");
});
