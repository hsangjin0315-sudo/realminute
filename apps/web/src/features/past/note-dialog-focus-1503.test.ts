import assert from "node:assert/strict";
import { afterEach, beforeEach, describe, it } from "node:test";

const keys = ["window", "document"] as const;
const original = keys.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));

let timers: Array<() => void> = [];
let titleEl: { disabled: boolean; focused: number; focus(): void };
let panelEl: { focused: number; focus(): void };
let dialogPresent = false;

beforeEach(() => {
  timers = [];
  dialogPresent = false;
  titleEl = { disabled: false, focused: 0, focus() { this.focused += 1; } };
  panelEl = { focused: 0, focus() { this.focused += 1; } };
  Object.defineProperty(globalThis, "window", { configurable: true, value: {
    setTimeout: (fn: () => void) => { timers.push(fn); return timers.length; },
    clearTimeout() {},
  } });
  Object.defineProperty(globalThis, "document", { configurable: true, value: {
    querySelector: (sel: string) => {
      if (sel === '[role="dialog"], [role="alertdialog"]') return dialogPresent ? {} : null;
      if (sel === "#note-title") return titleEl;
      if (sel === "#panel-note") return panelEl;
      return null;
    },
  } });
});

afterEach(() => {
  keys.forEach((key, index) => {
    const descriptor = original[index];
    if (descriptor) Object.defineProperty(globalThis, key, descriptor);
    else Reflect.deleteProperty(globalThis, key);
  });
});

function rounds(n: number): void {
  for (let i = 0; i < n; i += 1) {
    const run = timers.splice(0);
    if (run.length === 0) return;
    for (const fn of run) fn();
  }
}

describe("note focus waits while a modal dialog is open (#1503)", () => {
  it("does not move focus into the background note while the join dialog is open", async () => {
    const announce = await import("./note-announce.ts");
    dialogPresent = true;
    announce.focusNoteTitle(() => true);
    assert.equal(titleEl.focused, 0);
    assert.equal(panelEl.focused, 0);
    assert.equal(timers.length, 1);
    dialogPresent = false;
    rounds(5);
    assert.equal(titleEl.focused, 1);
  });

  it("waits out a dialog that opens mid-retry, then moves focus into the note", async () => {
    const announce = await import("./note-announce.ts");
    titleEl.disabled = true;
    announce.focusNoteTitle(() => true);
    assert.equal(titleEl.focused, 0);
    titleEl.disabled = false;
    dialogPresent = true;
    rounds(5);
    assert.equal(titleEl.focused, 0);
    dialogPresent = false;
    rounds(5);
    assert.equal(titleEl.focused, 1);
  });

  it("still moves focus at once when no dialog is open", async () => {
    const announce = await import("./note-announce.ts");
    announce.focusNoteTitle(() => true);
    assert.equal(titleEl.focused, 1);
    assert.equal(timers.length, 0);
  });
});
