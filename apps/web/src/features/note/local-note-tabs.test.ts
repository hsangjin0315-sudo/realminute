import assert from "node:assert/strict";
import { afterEach, beforeEach, describe, it } from "node:test";
import { config } from "../../lib/config.ts";
import * as here from "./local-note.ts";
import { asProductPage } from "../../lib/product-page.ts";

type Tab = typeof here;
const secondTab = "./local-note.ts?second-tab";
const there: Tab = await import(secondTab);
const tabs: Record<string, Tab> = { A: here, B: there };

const { EMPTY_LOCAL_INFO } = here;
const SHARED = "ax-meetings-local-note";
const originalStorage = Object.getOwnPropertyDescriptor(globalThis, "localStorage");
const originalConfig = { ...config };
let store: Map<string, string>;
let full: boolean;

const signIn = (email: string) => { config.userEmail = email; };
const shown = (tab: Tab) => tab.readLocalNote()?.info.title ?? "";
const type = (tab: Tab, title: string) => {
  const note = tab.readLocalNote();
  return tab.writeLocalNote({ info: { ...EMPTY_LOCAL_INFO, title }, blocks: [], sent: null, owner: note?.owner });
};
const leftTitles = (tab: Tab) => tab.leftNotes(new Set()).map((x) => x.note.info.title);

function open(tab: Tab) {
  const account = config.userEmail;
  signIn("nobody@example.com");
  tab.readLocalNote();
  signIn(account);
  return shown(tab);
}

beforeEach(() => {
  store = new Map();
  full = false;
  asProductPage(true);
  signIn("");
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
    getItem: (k: string) => store.get(k) ?? null,
    setItem: (k: string, v: string) => { if (full) throw new DOMException("Synthetic quota", "QuotaExceededError"); store.set(k, v); },
    removeItem: (k: string) => { store.delete(k); },
    get length() { return store.size; },
    key: (i: number) => [...store.keys()][i] ?? null,
  } });
});

afterEach(() => {
  Object.assign(config, originalConfig);
  if (originalStorage) Object.defineProperty(globalThis, "localStorage", originalStorage);
  else Reflect.deleteProperty(globalThis, "localStorage");
});

describe("two tabs with one device note", () => {
  it("keeps what each tab typed after both opened a blank note", () => {
    open(here); open(there);
    type(here, "MINE");
    type(there, "THEIRS");
    assert.deepEqual([shown(there), leftTitles(there)], ["THEIRS", ["MINE"]]);
    assert.deepEqual(leftTitles(here), [], "this tab's own words are on its screen, not left behind");
  });

  it("keeps one copy per tab however often they take turns", () => {
    open(here); open(there);
    for (let i = 0; i < 5; i++) { type(here, `MINE ${i}`); type(there, `THEIRS ${i}`); }
    assert.deepEqual(leftTitles(there), ["MINE 4"]);
  });

  it("removes a tab's set-aside words when that tab erases them", () => {
    open(here); open(there);
    type(here, "MINE");
    type(there, "THEIRS");
    here.clearLocalNote();
    open(here);
    assert.doesNotMatch(JSON.stringify([...store]), /MINE/);
    assert.deepEqual(leftTitles(here), ["THEIRS"]);
  });

  it("removes a tab's set-aside words when that tab empties its note", () => {
    open(here); open(there);
    type(here, "MINE");
    type(there, "THEIRS");
    type(here, "");
    assert.doesNotMatch(JSON.stringify([...store]), /MINE/);
    assert.match(JSON.stringify([...store]), /THEIRS/);
  });

  it("keeps what another tab saved after this tab removed its note", () => {
    open(here); open(there);
    type(here, "MINE");
    here.clearLocalNote();
    type(there, "THEIRS");
    type(here, "MINE again");
    assert.deepEqual([shown(here), leftTitles(here)], ["MINE again", ["THEIRS"]]);
  });

  it("takes the latest signed-out words, not the ones this tab saw before signing in", () => {
    open(here); open(there);
    type(here, "seen words");
    type(there, "newer words");
    signIn("a@example.com");
    assert.equal(here.takeLeftNote(SHARED), true);
    assert.equal(shown(here), "newer words");
  });

  it("sets nothing aside when both tabs show the same words", () => {
    signIn("a@example.com");
    open(here);
    type(here, "SAME");
    open(there);
    here.claimLocalNote("recording");
    there.claimLocalNote("another recording");
    here.reconcileStoredNote();
    assert.deepEqual([shown(here), store.size], ["SAME", 1]);
  });

  it("does not write over or remove another tab's words when no room is left to set them aside", () => {
    open(here); open(there);
    type(there, "THEIRS");
    full = true;
    assert.equal(type(here, "MINE"), false);
    assert.equal(shown(here), "MINE");
    assert.equal(here.reconcileStoredNote(), false, "words held only by this window stay on screen");
    assert.equal(shown(here), "MINE");
    here.clearLocalNote();
    assert.match(store.get(SHARED) ?? "", /THEIRS/);
  });

  it("keeps a recording's words on screen when no room is left to store them", () => {
    signIn("a@example.com");
    open(here);
    type(here, "stored words");
    here.openRecordingNote("first", true, true);
    full = true;
    type(here, "unstored words");
    here.leaveEarlierRecordingNote();
    assert.equal(shown(here), "unstored words");
    full = false;
    here.closeRecordingNote();
  });

  it("leaves words that went with one upload behind, but not when the same file is sent again", () => {
    signIn("a@example.com");
    open(here);
    here.writeLocalNote({ info: { ...EMPTY_LOCAL_INFO, title: "sent words" }, blocks: [], sent: { info: EMPTY_LOCAL_INFO, blocks: [] }, owner: "upload:same" });
    assert.equal(here.leaveEarlierRecordingNote("upload:same"), false);
    assert.equal(shown(here), "sent words");
    assert.equal(here.leaveEarlierRecordingNote("upload:other"), true);
    assert.equal(shown(here), "");
    assert.equal(here.recordingNote("upload:same")?.info.title, "sent words");
  });

  it("keeps unstored words typed on a main version memo another tab numbered", () => {
    asProductPage(false);
    signIn("a@example.com");
    open(here);
    signIn("nobody@example.com");
    here.readLocalNote();
    signIn("a@example.com");
    store.set(SHARED, JSON.stringify({ v: 1, info: { ...EMPTY_LOCAL_INFO, title: "main words" }, blocks: [], sent: null }));
    assert.equal(shown(here), "main words");
    full = true;
    type(here, "main words and more");
    store.delete(`${SHARED}:a@example.com`);
    here.numberStoredNote([]);
    assert.equal(shown(here), "main words and more");
  });

  it("shows an account's set-aside words to that account only", () => {
    signIn("a@example.com");
    open(here); open(there);
    type(here, "MINE");
    type(there, "THEIRS");
    assert.deepEqual(leftTitles(there), ["MINE"]);
    const [left] = there.leftNotes(new Set());
    for (const other of ["b@example.com", ""]) {
      signIn(other);
      open(there);
      assert.deepEqual(leftTitles(there), []);
      assert.equal(shown(there), "");
      assert.equal(there.takeLeftNote(left.at), false);
    }
  });

  for (const [who, account, starts] of [
    ["temporary", "", ["take", "decline"]],
    ["signed-in", "a@example.com", ["start"]],
  ] as const) {
    it(`loses no words in any five steps of typing, erasing, reloading and ${who} recording`, () => {
      const events = ["A", "B"].flatMap((name) => ["type", "erase", "reload", "stop", ...starts].map((what) => [name, what] as const));
      let runs = 0;
      const run = (steps: (readonly [string, string])[]): boolean => {
        store.clear();
        for (const tab of Object.values(tabs)) { tab.closeRecordingNote(); store.clear(); signIn(account); open(tab); }
        const wanted = new Set<string>();
        const recorded: string[] = [];
        let recorder = "";
        let refused = new Set<string>();
        let typed = 0;
        for (const [name, what] of steps) {
          const tab = tabs[name];
          const before = shown(tab);
          if (what === "type" || what === "erase") {
            wanted.delete(before);
            const words = what === "type" ? `words-${typed++}.` : "";
            type(tab, words);
            if (words) wanted.add(words);
          } else if (what === "reload") {
            if (recorder === name) return false;
            open(tab);
          } else if (what === "stop") {
            if (recorder !== name) return false;
            assert.ok(!refused.has(before), `declined words were recorded: ${steps.join(" ")}`);
            recorded.push(before);
            tab.clearLocalNote();
            if (account) tab.claimLocalNote("recording");
            else tab.closeRecordingNote();
            recorder = "";
          } else {
            if (recorder) return false;
            if (before) wanted.add(before);
            tab.reconcileStoredNote();
            refused = new Set(what === "decline" ? Array.from({ length: typed }, (_, i) => `words-${i}.`) : []);
            if (account) tab.claimLocalNote("recording");
            else {
              if (what === "take") tab.confirmNoteAuthor();
              tab.openRecordingNote("recording", what === "take");
            }
            recorder = name;
          }
        }
        runs += 1;
        for (const tab of Object.values(tabs)) tab.closeRecordingNote();
        open(here);
        const found = JSON.stringify([recorded, shown(here), leftTitles(here)]);
        for (const words of wanted) assert.ok(found.includes(words), `${words} lost: ${steps.map((s) => s.join(":")).join(" ")}`);
        return true;
      };
      const walk = (steps: (readonly [string, string])[], depth: number) => {
        if (run(steps) && depth) for (const event of events) walk([...steps, event], depth - 1);
      };
      walk([], 5);
      assert.ok(runs > 10_000);
    });
  }

  it("gives each signed-in recording its own words in any order of typing, closing, resuming and recording", () => {
    const ACCOUNT = "a@example.com";
    const events = ["A", "B"].flatMap((name) => ["type", "erase", "reload", "start", "stop", "close", "resume"].map((what) => [name, what] as const));
    let runs = 0;
    const closeTab = (tab: Tab) => {
      signIn("nobody@example.com");
      tab.closeRecordingNote();
      tab.clearLocalNote();
      signIn(ACCOUNT);
    };
    const run = (steps: (readonly [string, string])[]): boolean => {
      for (const tab of Object.values(tabs)) closeTab(tab);
      store.clear();
      for (const tab of Object.values(tabs)) open(tab);
      const wanted = new Set<string>();
      const typedDuring = new Map<string, string>();
      const expected = new Map<string, string>();
      const recorded = new Map<string, string>();
      const live: Record<string, string> = {};
      let typed = 0;
      let made = 0;
      const seal = (tab: Tab, key: string) => {
        recorded.set(key, tab.recordingNote(key)?.info.title ?? "");
        tab.dropRecordingNote(key);
      };
      for (const [name, what] of steps) {
        const tab = tabs[name];
        const key = live[name];
        const before = shown(tab);
        if (what === "type" || what === "erase") {
          wanted.delete(before);
          const words = what === "type" ? `words-${typed++}.` : "";
          type(tab, words);
          if (words) wanted.add(words);
          if (words && key) typedDuring.set(words, key);
        } else if (what === "reload") {
          if (key) return false;
          closeTab(tab);
          open(tab);
        } else if (what === "start") {
          if (key) return false;
          tab.leaveEarlierRecordingNote();
          tab.reconcileStoredNote();
          live[name] = `recording-${made++}`;
          tab.openRecordingNote(live[name], true, true);
        } else if (what === "stop") {
          if (!key) return false;
          recorded.set(key, before);
          expected.set(key, before);
          tab.clearLocalNote();
          tab.openFollowUpNote(key);
          delete live[name];
        } else if (what === "close") {
          if (!key) return false;
          expected.set(key, before);
          closeTab(tab);
          open(tab);
          delete live[name];
        } else {
          const waiting = [...expected.keys()].filter((k) => !recorded.has(k));
          if (!waiting.length) return false;
          for (const k of waiting) seal(tab, k);
        }
      }
      runs += 1;
      const order = steps.map((x) => x.join(":")).join(" ");
      for (const [key] of expected) if (!recorded.has(key)) seal(there, key);
      for (const [key, words] of expected) assert.equal(recorded.get(key), words, `${key} lost its words: ${order}`);
      for (const [words, key] of typedDuring) {
        for (const [other, title] of recorded) assert.ok(other === key || title !== words, `${words} joined ${other}: ${order}`);
      }
      const found = JSON.stringify([[...recorded.values()], ...store.values()]);
      for (const words of wanted) assert.ok(found.includes(words), `${words} lost: ${order}`);
      return true;
    };
    const walk = (steps: (readonly [string, string])[], depth: number) => {
      if (run(steps) && depth) for (const event of events) walk([...steps, event], depth - 1);
    };
    walk([], 5);
    assert.ok(runs > 10_000);
  });
});
