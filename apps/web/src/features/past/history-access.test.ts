import assert from "node:assert/strict";
import { afterEach, beforeEach, test } from "node:test";
import { eraseAccountRecord } from "../../lib/account-record.ts";
import { config } from "../../lib/config.ts";
import { scopeHistory } from "../../lib/meeting-history.ts";
import { listCacheKey, saveList } from "../../lib/swr-cache.ts";
import { DEFAULT_FILTERS, FILTER_KEY, pastStore, refreshSessions } from "./past-store.ts";

const originalFetch = globalThis.fetch;
const originalUser = config.userEmail;
const places = ["localStorage", "sessionStorage"] as const;
const originals = places.map(key => Object.getOwnPropertyDescriptor(globalThis, key));
const alice = "alice@example.com";
const row = { session_id: "source", title: "예시 회의", status: "completed" };
const first = listCacheKey(alice, { ...DEFAULT_FILTERS });
const second = listCacheKey(alice, { ...DEFAULT_FILTERS, project: "alpha" });

beforeEach(() => {
  for (const place of places) {
    const data = new Map<string, string>();
    Object.defineProperty(globalThis, place, { configurable: true, value: {
      get length() { return data.size; },
      key: (i: number) => [...data.keys()][i] ?? null,
      getItem: (key: string) => data.get(key) ?? null,
      setItem: (key: string, value: string) => data.set(key, value),
      removeItem: (key: string) => data.delete(key),
    } });
  }
  config.userEmail = alice;
  scopeHistory(alice);
  pastStore.set({ filters: DEFAULT_FILTERS, sessions: [] });
  for (const key of [first, second]) assert(saveList(localStorage, key, [row], 1, Date.now()));
  sessionStorage.setItem(FILTER_KEY, JSON.stringify({ q: row.title }));
});

afterEach(() => {
  config.userEmail = originalUser;
  globalThis.fetch = originalFetch;
  places.forEach((key, i) => {
    const original = originals[i];
    if (original) Object.defineProperty(globalThis, key, original);
    else Reflect.deleteProperty(globalThis, key);
  });
});

test("sign-out drops all meeting lists and searches but preserves drafts and recording notes", () => {
  const kept = ["ax-meetings-draft", "ax-meetings-local-note:recording:alice:demo"];
  for (const key of kept) localStorage.setItem(key, "unfinished");
  eraseAccountRecord();
  eraseAccountRecord();
  assert.equal(localStorage.getItem(first), null);
  assert.equal(localStorage.getItem(second), null);
  assert.equal(sessionStorage.getItem(FILTER_KEY), null);
  for (const key of kept) assert.equal(localStorage.getItem(key), "unfinished");
});

test("a late successful list response cannot repopulate a signed-out cache", async () => {
  globalThis.fetch = async () => Response.json({ sessions: [row] });
  const reading = refreshSessions();
  assert.deepEqual(pastStore.get().sessions, [row]);
  eraseAccountRecord();
  await reading;
  await refreshSessions();
  assert.equal(localStorage.getItem(first), null);
  assert.deepEqual(pastStore.get().sessions, []);
});

test("a new account drops earlier lists even when the new request fails", async () => {
  config.userEmail = "bob@example.com";
  globalThis.fetch = async () => Response.json({ error: "예시 오류" }, { status: 503 });
  await refreshSessions();
  assert.equal(localStorage.getItem(first), null);
  assert.equal(localStorage.getItem(second), null);
  assert.equal(sessionStorage.getItem(FILTER_KEY), null);
});

test("a full refresh cannot leave a revoked meeting under a different filter", async () => {
  globalThis.fetch = async () => Response.json({ sessions: [] });
  await refreshSessions(true, true);
  assert(!localStorage.getItem(first)?.includes(row.title));
  assert(!localStorage.getItem(second)?.includes(row.title));
});
