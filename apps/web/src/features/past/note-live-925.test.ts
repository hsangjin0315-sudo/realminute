import assert from "node:assert/strict";
import { afterEach, beforeEach, describe, it } from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";

const keys = ["window", "navigator", "localStorage", "document", "HTMLTextAreaElement", "HTMLInputElement", "location", "history", "sessionStorage"] as const;
const original = keys.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));
const originalFetch = globalThis.fetch;

let timers: Array<() => void>;
let deferred: Array<() => void>;
let titleEl: { disabled: boolean; focused: number; focus(): void };
let panelEl: { focused: number; focus(): void };
let titlePresent = true;

beforeEach(() => {
  timers = [];
  deferred = [];
  titlePresent = true;
  titleEl = { disabled: false, focused: 0, focus() { this.focused += 1; } };
  panelEl = { focused: 0, focus() { this.focused += 1; } };
  const storage = new Map<string, string>();
  for (const [key, value] of Object.entries({
    window: {
      setTimeout: (fn: () => void) => { timers.push(fn); return timers.length; },
      clearTimeout() {}, setInterval: () => 0, clearInterval: {},
      requestAnimationFrame: (fn: () => void) => { deferred.push(fn); return deferred.length; },
      addEventListener() {}, removeEventListener() {}, confirm: () => false,
    },
    navigator: { onLine: true },
    localStorage: { getItem: (k: string) => storage.get(k) ?? null, setItem: (k: string, v: string) => { storage.set(k, v); }, removeItem: (k: string) => { storage.delete(k); }, get length() { return storage.size; }, key: (i: number) => [...storage.keys()][i] ?? null },
    sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    document: {
      activeElement: null, visibilityState: "visible",
      querySelector: (sel: string) => {
        if (sel === "#note-title") return titlePresent ? titleEl : null;
        if (sel === "#panel-note") return panelEl;
        return null;
      },
      getElementById: () => null, addEventListener() {}, removeEventListener() {},
    },
    location: { protocol: "https:", host: "realminute.example", hash: "", pathname: "/", search: "" },
    history: { replaceState() {} },
    HTMLTextAreaElement: class {}, HTMLInputElement: class {},
  })) Object.defineProperty(globalThis, key, { configurable: true, value });
});

afterEach(() => {
  globalThis.fetch = originalFetch;
  keys.forEach((key, index) => {
    const descriptor = original[index];
    if (descriptor) Object.defineProperty(globalThis, key, descriptor);
    else Reflect.deleteProperty(globalThis, key);
  });
});

function drain(): void {
  for (let guard = 0; guard < 600 && timers.length > 0; guard += 1) {
    for (const run of timers.splice(0)) run();
  }
}

async function announce() {
  const mod = await import("./note-announce.ts");
  mod.__resetNoteFocusForTest();
  timers = [];
  deferred = [];
  titleEl.disabled = false;
  titleEl.focused = 0;
  panelEl.focused = 0;
  titlePresent = true;
  return mod;
}

describe("note opening announcements, skip link and slow focus", () => {
  it("keeps the live region mounted from the first render and updates its contents", async () => {
    const mod = await announce();
    const { NoteLiveRegion } = await import("./note-live-region.ts");
    const empty = renderToStaticMarkup(createElement(NoteLiveRegion));
    assert.match(empty, /<p[^>]*role="status"[^>]*>/);
    assert.match(empty, /aria-live="polite"/);
    mod.announceNote(mod.noteOpenedText("Example s-open"));
    const filled = renderToStaticMarkup(createElement(NoteLiveRegion));
    assert.match(filled, /<p[^>]*role="status"[^>]*>/);
    assert.match(filled, /aria-live="polite"/);
    assert.ok(filled.includes("Example s-open"));
    assert.ok(!empty.includes("Example s-open"));
  });

  it("repeats an identical announcement through a clear and update step", async () => {
    const mod = await announce();
    const { NoteLiveRegion } = await import("./note-live-region.ts");
    const text = mod.noteOpenedText("Example s-same");
    mod.announceNote(text);
    const first = mod.noteAnnounce.get();
    assert.equal(first.text, text);
    mod.announceNote(text);
    assert.equal(mod.noteAnnounce.get().text, "");
    assert.equal(timers.length, 0);
    await Promise.resolve();
    const second = mod.noteAnnounce.get();
    assert.equal(second.text, text);
    assert.ok(second.id !== first.id);
    assert.ok(renderToStaticMarkup(createElement(NoteLiveRegion)).includes("Example s-same"));
  });

  it("reveals the note before focusing it when the skip link runs on a narrow list", async () => {
    const mod = await announce();
    let prevented = 0;
    let revealed = 0;
    mod.activateNoteSkip({
      narrow: true, listView: true,
      preventDefault: () => { prevented += 1; },
      revealNote: () => { revealed += 1; },
      defer: (fn) => { deferred.push(fn); },
    });
    assert.equal(prevented, 1);
    assert.equal(revealed, 1);
    assert.equal(deferred.length, 1);
    assert.equal(panelEl.focused, 0);
    for (const run of deferred.splice(0)) run();
    assert.equal(panelEl.focused, 1);
  });

  it("leaves the anchor alone on wide screens and when the note is already shown", async () => {
    const mod = await announce();
    for (const deps of [
      { narrow: false, listView: true },
      { narrow: true, listView: false },
      { narrow: false, listView: false },
    ]) {
      let prevented = 0;
      let revealed = 0;
      mod.activateNoteSkip({
        ...deps,
        preventDefault: () => { prevented += 1; },
        revealNote: () => { revealed += 1; },
        defer: (fn: () => void) => { deferred.push(fn); },
      });
      assert.equal(prevented, 0);
      assert.equal(revealed, 0);
    }
    assert.equal(deferred.length, 0);
    assert.equal(panelEl.focused, 0);
  });

  it("moves focus into the title after it stays disabled past one second", async () => {
    const mod = await announce();
    titleEl.disabled = true;
    let consumed = 0;
    mod.focusNoteTitle(() => true, undefined, () => { consumed += 1; });
    for (let i = 0; i < 25; i += 1) {
      assert.equal(timers.length, 1);
      for (const run of timers.splice(0)) run();
    }
    assert.equal(titleEl.focused, 0);
    assert.equal(consumed, 0);
    titleEl.disabled = false;
    drain();
    assert.equal(titleEl.focused, 1);
    assert.equal(panelEl.focused, 0);
    assert.equal(consumed, 1);
    assert.equal(timers.length, 0);
  });

  it("focuses the note section when the title never becomes available", async () => {
    const mod = await announce();
    titleEl.disabled = true;
    let consumed = 0;
    mod.focusNoteTitle(() => true, undefined, () => { consumed += 1; });
    drain();
    assert.equal(titleEl.focused, 0);
    assert.equal(panelEl.focused, 1);
    assert.equal(consumed, 1);
    assert.equal(timers.length, 0);
  });

  it("abandons the request once its view is superseded", async () => {
    const mod = await announce();
    titleEl.disabled = true;
    let consumed = 0;
    mod.focusNoteTitle(() => false, undefined, () => { consumed += 1; });
    assert.equal(timers.length, 0);
    drain();
    assert.equal(titleEl.focused, 0);
    assert.equal(panelEl.focused, 0);
    assert.equal(consumed, 0);
  });
});
