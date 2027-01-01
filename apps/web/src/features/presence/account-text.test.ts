import assert from "node:assert/strict";
import { afterEach, beforeEach, describe, it } from "node:test";
import { config } from "../../lib/config.ts";
import { asProductPage } from "../../lib/product-page.ts";
import { draftKey } from "../workspace/backfill.ts";
import { EMPTY_LOCAL_INFO, leftNotes, readLocalNote, writeLocalNote } from "../note/local-note.ts";
import { keepLines, migrateAndReadKeptLines } from "../note/memo-kept.ts";
import { keepAccountText } from "./account-text.ts";

const note = (title: string) => ({ info: { ...EMPTY_LOCAL_INFO, title }, blocks: [], sent: null });
const stored = new Map<string, string>();
const tabStored = new Map<string, string>();
const email = config.userEmail;
const places = ["localStorage", "sessionStorage"] as const;
let before: (PropertyDescriptor | undefined)[] = [];

const storage = (map: Map<string, string>) => ({
  getItem: (key: string) => map.get(key) ?? null,
  setItem: (key: string, value: string) => { map.set(key, value); },
  removeItem: (key: string) => { map.delete(key); },
  clear: () => { map.clear(); },
  key: (index: number) => [...map.keys()][index] ?? null,
  get length() { return map.size; },
});

beforeEach(() => {
  stored.clear();
  tabStored.clear();
  before = places.map((name) => Object.getOwnPropertyDescriptor(globalThis, name));
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: storage(stored) });
  Object.defineProperty(globalThis, "sessionStorage", { configurable: true, value: storage(tabStored) });
  asProductPage(true);
});

afterEach(() => {
  config.userEmail = email;
  places.forEach((name, i) => {
    const place = before[i];
    if (place) Object.defineProperty(globalThis, name, place);
    else Reflect.deleteProperty(globalThis, name);
  });
});

describe("what a confirmed desktop sign-out leaves on the PC", () => {
  it("keeps every account's own words and nothing else", () => {
    const kept = {
      "ax-meetings-local-note:id-alice": "alice note",
      "ax-meetings-local-note:kept:id-alice:d1": "alice left note",
      "ax-meetings-local-note:recording:id-alice:r1": "alice recording memo",
      "rmh:memo-kept:meeting-1:id-alice": "alice line",
      "enp-minute:account:id-alice:edit:meeting-1:v1": "alice minutes",
    };
    const dropped = {
      "ax-meetings-local-note": "nobody's note",
      "ax-meetings-local-note:temp:r1": "nobody's recording memo",
      "ax-meetings-local-note:kept::d1": "nobody's left note",
      "ax-meetings-local-note:recording::r1": "nobody's recording",
      "rmh:memo-kept:meeting-1": "nobody's line",
      "rmh:memo-pending:meeting-1": "nobody's older line",
      "enp-minute:edit:meeting-1:v1": "nobody's minutes",
      "ax-meetings-last-session": "meeting-1",
      "ax-meetings-prepared-session": "meeting-2",
      "rm-past-list-v1:alice%40example.com:x": "alice's meeting list",
      "realminute:something-added-later": "unknown",
    };
    for (const [key, value] of Object.entries({ ...kept, ...dropped })) stored.set(key, value);

    assert.equal(keepAccountText(), true);

    assert.deepEqual(Object.fromEntries(stored), kept);
  });

  it("keeps nothing the window held for this tab", () => {
    tabStored.set("ax-meetings-past-filter", JSON.stringify({ q: "alice search" }));
    tabStored.set("ax-meetings-past-filter-view", "meeting-1");

    assert.equal(keepAccountText(), true);

    assert.deepEqual(Object.fromEntries(tabStored), {});
  });

  it("keeps the drafts of accounts and drops those of nobody", () => {
    const alice = { sid: "m", account: "id-alice", lines: [{ id: "1", text: "alice" }] };
    const nobody = { sid: "m", lines: [{ id: "1", text: "nobody" }] };
    stored.set("ax-meetings-draft", JSON.stringify({ form: { title: "nobody" }, infoRecovery: [nobody], memoRecovery: [alice, nobody, null] }));

    assert.equal(keepAccountText(), true);

    assert.deepEqual(JSON.parse(stored.get("ax-meetings-draft")!), { infoRecovery: [], memoRecovery: [alice] });
  });

  it("drops a draft nobody can read without losing the other words", () => {
    stored.set("ax-meetings-draft", "{broken");
    stored.set("rmh:memo-kept:meeting-1:id-alice", "alice line");

    assert.equal(keepAccountText(), true);

    assert.deepEqual(Object.fromEntries(stored), { "rmh:memo-kept:meeting-1:id-alice": "alice line" });
  });

  it("shows the words to the account that wrote them and to no other", () => {
    const signIn = (who: string) => { config.userEmail = `${who}@example.com`; };
    const seen = () => ({
      line: migrateAndReadKeptLines("meeting-1").map((l) => l.text),
      note: readLocalNote()?.info.title ?? "",
      left: leftNotes(new Set()).length,
    });
    signIn("alice");
    keepLines("meeting-1", [{ id: "1", text: "alice line" }]);
    writeLocalNote(note("alice note"));
    stored.set(draftKey("meeting-1", 1, "alice@example.com"), "alice minutes");
    keepAccountText();

    signIn("bob");
    assert.deepEqual(seen(), { line: [], note: "", left: 0 });
    keepAccountText();

    signIn("alice");
    assert.deepEqual(seen(), { line: ["alice line"], note: "alice note", left: 0 });
    assert.equal(stored.get(draftKey("meeting-1", 1, "alice@example.com")), "alice minutes");
  });
});
