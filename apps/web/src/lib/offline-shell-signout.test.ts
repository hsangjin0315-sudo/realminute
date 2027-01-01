import { beforeEach, test } from "node:test";
import assert from "node:assert/strict";
import { config } from "./config.ts";
import { session } from "./csrf.ts";
import { tellTabsSignedOut } from "./live.ts";
import { forgetRecordingAccount, recordingGate } from "./offline-shell.ts";

const KEYS = ["principal", "user", "user-id"].map((name) => "realminute:device-recording-" + name);
const store = new Map<string, string>();
Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
  getItem: (key: string) => store.get(key) ?? null,
  setItem: (key: string, value: string) => { store.set(key, value); },
  removeItem: (key: string) => { store.delete(key); },
} });
const kept = () => KEYS.filter((key) => store.has(key));

function holdAnswer(): () => void {
  let release = () => {};
  const held = new Promise<void>((resolve) => { release = resolve; });
  globalThis.fetch = async () => { await held; return Response.json({ principal: "a".repeat(64) }); };
  return release;
}

beforeEach(() => {
  store.clear(); config.features = [...config.features, "accounts"]; config.userEmail = "a@example.com"; session().userId = "local:a";
});

test("an answer that arrives after another tab signed out writes no account back", async () => {
  const release = holdAnswer();
  const asked = recordingGate();
  tellTabsSignedOut();
  release();
  assert.equal(await asked, "signed-out");
  assert.deepEqual(kept(), []);
});

test("a mark that was there before the question, or one naming an account, does not drop the answer", async () => {
  for (const [before, during] of [["signed-out:1", "signed-out:1"], ["signed-out:1", "local:a"]]) {
    store.clear();
    store.set("realminute:page-account", before);
    const release = holdAnswer();
    const asked = recordingGate();
    store.set("realminute:page-account", during);
    release();
    assert.equal(await asked, "ok", during);
    assert.equal(kept().length, 3, during);
  }
});

test("an answer that arrives after signing out writes no account back", async () => {
  const release = holdAnswer();
  const asked = recordingGate();
  await forgetRecordingAccount();
  release();
  assert.equal(await asked, "signed-out");
  assert.deepEqual(kept(), []);
});

let tabs = 0;
async function openTab(): Promise<typeof import("./offline-shell.ts")> {
  const url = `./offline-shell.ts?tab=${++tabs}`;
  return import(url);
}

test("an account record another tab cleared stays cleared when an earlier answer arrives", async () => {
  const cases: Record<string, (() => void)[]> = {
    "a third tab of the same account wrote over the sign-out mark": [
      tellTabsSignedOut, () => store.set("realminute:page-account", "local:a"),
    ],
    "the server ended the session, so no mark was written": [],
    "another account signed in": [
      tellTabsSignedOut, () => store.set("realminute:page-account", "local:b"),
    ],
  };
  for (const [name, marks] of Object.entries(cases)) {
    for (const confirmedBefore of [true, false]) {
      store.clear();
      store.set("realminute:page-account", "local:a");
      const [asking, closing] = await Promise.all([openTab(), openTab()]);
      if (confirmedBefore) {
        holdAnswer()();
        assert.equal(await asking.recordingGate(), "ok");
      }
      const release = holdAnswer();
      const asked = asking.recordingGate();
      marks[0]?.();
      await closing.forgetRecordingAccount();
      marks[1]?.();
      release();
      const label = `${name}, confirmed before: ${confirmedBefore}`;
      assert.equal(await asked, "signed-out", label);
      assert.deepEqual(kept(), [], label);

      holdAnswer()();
      assert.equal(await asking.recordingGate(), "ok", `${label}: the next confirmed answer is kept`);
      assert.equal(kept().length, 3, label);
    }
  }
});

const INTAKE = "realminute-intake";
function watchRecordingStorage(): () => number {
  let touched = 0;
  const reach = () => { touched++; throw new Error("recording storage is not part of the account record"); };
  Object.defineProperty(globalThis, "indexedDB", { configurable: true, value: { open: reach, deleteDatabase: reach } });
  return () => touched;
}

async function signOutWithAnotherTabOpening(): Promise<void> {
  const leavingTab = await openTab();
  tellTabsSignedOut();
  await leavingTab.forgetRecordingAccount();
  const opened = await openTab();
  store.set("realminute:page-account", "local:a");
  holdAnswer()();
  assert.equal(await opened.recordingGate(), "ok", "the server has not handled the sign-out yet");
  store.set(INTAKE, "key of this account");
  assert.equal(kept().length, 3);
}

test("a tab opened before the server handled the sign-out leaves no account record", async () => {
  const touched = watchRecordingStorage();
  await signOutWithAnotherTabOpening();

  const loginScreen = await openTab();
  globalThis.fetch = async () => new Response("", { status: 401 });
  await loginScreen.forgetIfSignedOut();
  assert.deepEqual(kept(), []);
  assert.equal(store.has(INTAKE), false);
  assert.equal(touched(), 0);

  const again = await openTab();
  holdAnswer()();
  assert.equal(await again.recordingGate(), "ok", "the same account signs in again");
  assert.equal(kept().length, 3);
});

test("a failed or cut off sign-out keeps the record, the recordings and the same account's sign-in", async () => {
  const answers: Record<string, () => Promise<Response>> = {
    "still signed in": async () => Response.json({ user: "local:a" }),
    "server error": async () => new Response("", { status: 500 }),
    "no connection": async () => { throw new TypeError("fetch failed"); },
  };
  for (const [name, answer] of Object.entries(answers)) {
    store.clear();
    const touched = watchRecordingStorage();
    await signOutWithAnotherTabOpening();
    const loginScreen = await openTab();
    globalThis.fetch = answer;
    await loginScreen.forgetIfSignedOut().catch(() => {});
    assert.equal(kept().length, 3, name);
    assert.equal(store.has(INTAKE), true, name);
    assert.equal(touched(), 0, name);
    const again = await openTab();
    holdAnswer()();
    assert.equal(await again.recordingGate(), "ok", name);
  }
});
