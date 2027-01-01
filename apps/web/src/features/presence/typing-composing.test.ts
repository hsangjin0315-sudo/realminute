import assert from "node:assert/strict";
import { before, it, mock } from "node:test";

const handlers = new Map<string, ((ev: { target: unknown }) => void)[]>();
const fire = (name: string, target: unknown) => { for (const fn of handlers.get(name) ?? []) fn({ target }); };
const timers: (() => void)[] = [];
const field = () => ({ isConnected: true, dataset: {} as Record<string, string> });
let typing: typeof import("./typing.ts");
let past: typeof import("../past/past-store.ts");
let note: typeof import("../note/note-store.ts");

before(async () => {
  const on = (name: string, fn: (ev: { target: unknown }) => void) => { handlers.set(name, [...(handlers.get(name) ?? []), fn]); };
  Object.assign(globalThis, {
    window: { setTimeout: (fn: () => void) => timers.push(fn), clearTimeout: () => {}, setInterval: () => 0, clearInterval: () => {}, addEventListener: on },
    document: { activeElement: null, addEventListener: on, getElementById: () => null, querySelector: () => null },
  });
  typing = await import("./typing.ts");
  past = await import("../past/past-store.ts");
  note = await import("../note/note-store.ts");
  typing.startTyping();
});

it("composition that ends normally stops counting as composing", () => {
  const el = field();
  fire("compositionstart", el);
  assert.equal(typing.composingNow(), true);
  fire("compositionend", el);
  assert.equal(typing.composingNow(), false);
});

it("a field left without compositionend stops counting as composing", () => {
  const el = field();
  fire("compositionstart", el);
  fire("focusout", el);
  assert.equal(typing.composingNow(), false);
});

it("a field removed from the page without compositionend stops counting as composing", () => {
  const el = field();
  fire("compositionstart", el);
  el.isConnected = false;
  assert.equal(typing.composingNow(), false);
});

it("a field left without compositionend no longer marks this screen as composing there", () => {
  past.pastStore.set({ viewSid: "example-sid" });
  note.noteStore.set({ sid: "example-sid", mode: "meeting" });
  const el = { isConnected: true, dataset: { infoField: "title" } as Record<string, string> };
  fire("compositionstart", el);
  assert.notEqual(typing.typingStore.get().mine.composing, null);
  fire("focusout", el);
  assert.equal(typing.typingStore.get().mine.composing, null);
});

it("a box this screen typed in stays its own after the typing signal goes idle, until the screen leaves the box", async () => {
  const { lockedBy, receiveTyping } = await import("./typing-core.ts");
  past.pastStore.set({ viewSid: "example-sid" });
  note.noteStore.set({ sid: "example-sid", mode: "meeting" });
  const el = { isConnected: true, dataset: { infoField: "venue" } as Record<string, string> };
  const peer = receiveTyping(new Map(), { t: "typing", sid: "example-sid", field: "info:venue", on: true, screen: "screen-peer", who: "w-peer", name: "Peer" }, "screen-me", 0);
  const locked = () => lockedBy(peer, typing.typingStore.get().mine, "example-sid", "info:venue").length > 0;
  fire("focusin", el);
  assert.equal(locked(), true, "focusing alone does not claim the box");
  const start = Date.now();
  mock.method(Date, "now", () => start);
  fire("input", el);
  assert.equal(locked(), false, "typing claims it");
  mock.method(Date, "now", () => start + 1500);
  for (const fn of timers.splice(0)) fn();
  assert.equal(locked(), false, "the typing signal going idle does not give the box up");
  mock.restoreAll();
  fire("focusout", el);
  assert.equal(locked(), true, "leaving the box gives it up");
});
