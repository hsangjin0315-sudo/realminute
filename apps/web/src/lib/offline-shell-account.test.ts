import { beforeEach, test } from "node:test";
import assert from "node:assert/strict";
import { config } from "./config.ts";
import { session } from "./csrf.ts";
import { forgetRecordingAccount, openedAs, recordingGate } from "./offline-shell.ts";

const KEY = "realminute:device-recording-user-id";
const store = new Map<string, string>();
Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
  getItem: (key: string) => store.get(key) ?? null,
  setItem: (key: string, value: string) => { store.set(key, value); },
  removeItem: (key: string) => { store.delete(key); },
} });
const answers = (principal: string) => { globalThis.fetch = async () => Response.json({ principal: principal.repeat(64) }); };

beforeEach(() => {
  store.clear(); config.deviceOffline = false; config.offline = false; config.features = [...config.features, "accounts"];
  config.userEmail = ""; session().userId = ""; openedAs.user = ""; openedAs.principal = undefined;
});

let loads = 0;
async function loadPage(dataset: Record<string, string>): Promise<string> {
  Object.defineProperty(globalThis, "document", { configurable: true, value: { getElementById: () => ({ dataset }) } });
  const url = `./csrf.ts?page=${++loads}`;
  const fresh: typeof import("./csrf.ts") = await import(url);
  const { userId } = fresh.session();
  Reflect.deleteProperty(globalThis, "document");
  return userId;
}

test("the account a page acts as: a saved screen asks this device, a served page asks itself", async () => {
  for (const saved of [false, true]) {
    for (const inPage of [undefined, "local:old"]) {
      for (const kept of [undefined, "local:a", "a@example.com\"><"]) {
        store.clear();
        if (kept) store.set(KEY, kept);
        const dataset: Record<string, string> = {};
        if (saved) dataset.deviceOffline = "1";
        if (inPage) dataset.userId = inPage;
        const expected = saved ? (kept === "local:a" ? kept : "") : inPage ?? "";
        assert.equal(await loadPage(dataset), expected, JSON.stringify({ saved, inPage, kept }));
      }
    }
  }
});

test("the device keeps the account number only for the account it last confirmed", async () => {
  answers("a");
  session().userId = "local:a";
  await recordingGate();
  assert.equal(store.get(KEY), "local:a");

  session().userId = ""; config.userEmail = "b@example.com"; config.features = config.features.filter((f) => f !== "accounts"); answers("b");
  await recordingGate();
  assert.equal(store.get(KEY), undefined, "an e-mail is not an account number, and the earlier one must not stay");

  store.set(KEY, "local:a");
  openedAs.principal = "a".repeat(64); config.deviceOffline = true; answers("c"); session().userId = "local:a";
  await recordingGate();
  assert.equal(store.get(KEY), "local:a", "a refused account writes nothing");
});

test("signing out leaves no trace of the account on the device", async () => {
  config.features = config.features.filter((f) => f !== "accounts"); answers("a");
  session().userId = "local:a";
  await recordingGate();
  assert.ok(store.size > 0);
  await forgetRecordingAccount();
  await recordingGate();
  assert.deepEqual([...store], []);
});
