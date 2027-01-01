import { afterEach, beforeEach, describe, it } from "node:test";
import assert from "node:assert/strict";
import { focusSoon, refocusIfLost } from "./focus.ts";

const originalWindow = (globalThis as Record<string, unknown>).window;
const originalDocument = (globalThis as Record<string, unknown>).document;

describe("pending focus repair keeps a user's moved focus (#864)", () => {
  let focused = 0;
  let timers: Array<() => void> = [];
  let doc: { body: object; activeElement: object } & Record<string, unknown>;
  let elsewhere = {};
  let button = { disabled: true, focus() { focused += 1; } };

  beforeEach(() => {
    focused = 0;
    timers = [];
    const body = {};
    elsewhere = {};
    button = { disabled: true, focus() { focused += 1; } };
    doc = {
      body,
      activeElement: body,
      querySelector: () => button,
    };
    Object.defineProperty(globalThis, "window", { configurable: true, writable: true, value: {
      setTimeout: (fn: () => void) => { timers.push(fn); return timers.length; },
      clearTimeout: () => {},
    } });
    Object.defineProperty(globalThis, "document", { configurable: true, writable: true, value: doc });
  });

  afterEach(() => {
    (globalThis as Record<string, unknown>).window = originalWindow;
    (globalThis as Record<string, unknown>).document = originalDocument;
  });

  function drain(): void {
    for (const run of timers.splice(0)) run();
  }

  it("does not steal focus when the user moves it before a pending retry runs", () => {
    refocusIfLost(() => button, 5);
    assert.equal(focused, 0);
    assert.equal(timers.length, 1);
    doc.activeElement = elsewhere;
    button.disabled = false;
    drain();
    assert.equal(focused, 0);
    assert.equal(timers.length, 0);
  });

  it("repairs focus on retry while focus is still lost", () => {
    refocusIfLost(() => button, 5);
    assert.equal(timers.length, 1);
    button.disabled = false;
    drain();
    assert.equal(focused, 1);
    assert.equal(timers.length, 0);
  });

  it("keeps retrying while the button stays disabled and focus stays lost", () => {
    focusSoon(() => button, 5);
    assert.equal(timers.length, 1);
    drain();
    assert.equal(focused, 0);
    assert.equal(timers.length, 1);
  });

  it("stops a superseded repair before querying a replacement target on BODY", () => {
    let current = true;
    let queries = 0;
    refocusIfLost(() => { queries += 1; return button; }, 5, () => current);
    assert.equal(timers.length, 1);
    assert.equal(queries, 1);
    current = false;
    button = { disabled: false, focus() { focused += 1; } };
    assert.equal(doc.activeElement, doc.body);
    drain();
    assert.equal(focused, 0);
    assert.equal(queries, 1);
    assert.equal(timers.length, 0);
  });

  it("does not begin a repair for a superseded action", () => {
    refocusIfLost(() => { focused += 1; return button; }, 5, () => false);
    assert.equal(focused, 0);
    assert.equal(timers.length, 0);
  });

  it("rechecks the originating action immediately before focusing", () => {
    let current = true;
    button.disabled = false;
    refocusIfLost(() => { current = false; return button; }, 5, () => current);
    assert.equal(focused, 0);
    assert.equal(timers.length, 0);
  });
});
