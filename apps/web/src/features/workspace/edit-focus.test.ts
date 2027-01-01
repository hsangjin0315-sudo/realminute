import assert from "node:assert/strict";
import { after, afterEach, beforeEach, describe, it, mock } from "node:test";
import * as Y from "yjs";
import { toB64 } from "./coedit-core.ts";
import { liveStore, startLive } from "../../lib/live.ts";
import { __editTest, editOp, editStore, watchEscapeCancel } from "./edit-store.ts";
import { wsStore } from "./workspace-store.ts";
import { answerConfirms } from "../../lib/confirm-fake.ts";
import { closeUnansweredConfirm } from "../../lib/notice-fakes.ts";
import { confirmPending } from "../../lib/confirm.ts";

const globals = globalThis as unknown as Record<string, unknown>;
const descriptors = new Map<string, PropertyDescriptor | undefined>(["window", "document", "localStorage", "WebSocket", "location"].map(
  (key) => [key, Object.getOwnPropertyDescriptor(globalThis, key)],
));
const initialWorkspace = structuredClone(wsStore().get());
const initialLive = structuredClone(liveStore.get());
let drafts: Map<string, string>;
let focusedSource = 0;
let focusedEdit = 0;
let timers: Array<() => void>;
let keyListeners: Array<(ev: unknown) => void>;
let confirmAsks: string[];
let stopAnswering: () => void;
const canonicalInfo = { title: "Demo current title", meeting_date: "2026-10-18", meeting_time: "14:00~15:00",
  venue: "Demo current venue", participantsText: "Demo group: Current editor", agenda: "Demo current agenda", project: "Demo current project" };

class Socket {
  static OPEN = 1;
  static CONNECTING = 0;
  readyState = 1;
  send(_message: string): void {}
}
function select(sid = "demo-focus", text = "Demo original minutes", version = 1): void {
  wsStore().set({ sid, currentMinutesRaw: text, currentVersion: version });
}

describe("minutes editor keyboard focus across open, save and cancel", () => {
  beforeEach(() => {
    drafts = new Map();
    focusedSource = 0;
    focusedEdit = 0;
    timers = [];
    keyListeners = [];
    confirmAsks = [];
    stopAnswering = answerConfirms((ask) => { confirmAsks.push(ask.title); return true; });
    const sourceEl = { id: "mtg-edit-source-past", tagName: "TEXTAREA", setSelectionRange() {}, get disabled() { return editStore().get().busy; },
      focus() { if (!this.disabled) { focusedSource += 1; (globals.document as { activeElement: unknown }).activeElement = this; } } };
    const editButtonEl = { focus() { focusedEdit += 1; } };
    globals.window = {
      setTimeout: (callback: () => void) => { timers.push(callback); return timers.length; },
      clearTimeout: () => {},
      addEventListener: () => {},
      requestAnimationFrame: () => 1,
    };
    globals.document = {
      activeElement: null,
      getElementById: (id: string) => id === "mtg-edit-source-past" ? sourceEl : null,
      querySelector: (sel: string) => sel === 'button[aria-label="편집"]' ? editButtonEl : null,
      addEventListener: (type: string, fn: (ev: unknown) => void) => { if (type === "keydown") keyListeners.push(fn); },
      removeEventListener: (_type: string, fn: unknown) => { keyListeners = keyListeners.filter((f) => f !== fn); },
    };
    globals.localStorage = {
      get length() { return drafts.size; }, key: (index: number) => [...drafts.keys()][index] ?? null,
      getItem: (key: string) => drafts.get(key) ?? null,
      setItem: (key: string, text: string) => { drafts.set(key, text); },
      removeItem: (key: string) => { drafts.delete(key); },
    };
    globals.WebSocket = Socket;
    globals.location = { protocol: "http:", host: "localhost" };
    startLive();
    __editTest.reset();
    wsStore().set(structuredClone(initialWorkspace));
    liveStore.set({ ...structuredClone(initialLive), link: "up" });
    editOp();
    mock.method(globalThis, "fetch", async (url: string) => {
      if (String(url).endsWith("/minutes/edit")) return Response.json({ ok: true, version: 2, base_version: 1, hwpx: [] });
      if (String(url).includes("/minutes?")) return Response.json({ ok: true, minutes: "Demo saved minutes", version: 2, info: canonicalInfo });
      return Response.json({ ok: true, html: "<p>Demo preview</p>", errors: [] });
    });
  });
  afterEach(() => {
    stopAnswering();
    closeUnansweredConfirm();
    __editTest.reset();
    wsStore().set(structuredClone(initialWorkspace));
    liveStore.set(structuredClone(initialLive));
    mock.restoreAll();
  });
  after(() => {
    for (const [key, descriptor] of descriptors) {
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else delete globals[key];
    }
  });

  it("moves focus into the source box once the shared editor is ready", async () => {
    select();
    await editOp().start();
    assert.equal(editStore().get().open, true);
    focusedSource = 0;
    __editTest.handle({ t: "edit.state", sid: "demo-focus", base: 1, updates: [], seed: true,
      join: __editTest.admission().join, room: "room-ready" });
    assert.equal(editStore().get().busy, false);
    assert.ok(focusedSource > 0, "opening the editor focuses the source box when ready");
  });

  it("leaves focus where the user moved it when the shared editor rejoins", async () => {
    select();
    await editOp().start();
    __editTest.handle({ t: "edit.state", sid: "demo-focus", base: 1, updates: [], seed: true,
      join: __editTest.admission().join, room: "room-first" });
    assert.ok(focusedSource > 0);
    focusedSource = 0;
    __editTest.handle({ t: "edit.state", sid: "demo-focus", base: 1, updates: [], seed: true,
      join: __editTest.admission().join, room: "room-first" });
    assert.equal(focusedSource, 0, "a rejoin does not pull focus back into the source box");
  });

  it("keeps focus in an info field the user picked before the shared editor was ready", async () => {
    select();
    await editOp().start();
    (globals.document as { activeElement: unknown }).activeElement = { id: "note-agenda", tagName: "TEXTAREA" };
    __editTest.handle({ t: "edit.state", sid: "demo-focus", base: 1, updates: [], seed: true,
      join: __editTest.admission().join, room: "room-ready" });
    for (let i = 0; i < 3; i += 1) timers.splice(0).forEach((fn) => fn());
    assert.equal(focusedSource, 0, "typing in the agenda is not redirected into the minutes body");
  });

  it("does not pull focus back after the user left the source box", async () => {
    select();
    await editOp().start();
    __editTest.handle({ t: "edit.state", sid: "demo-focus", base: 1, updates: [], seed: true,
      join: __editTest.admission().join, room: "room-ready" });
    assert.equal(focusedSource, 1);
    (globals.document as { activeElement: unknown }).activeElement = { id: "note-agenda", tagName: "TEXTAREA" };
    for (let i = 0; i < 3; i += 1) timers.splice(0).forEach((fn) => fn());
    assert.equal(focusedSource, 1, "a pending retry from opening does not steal focus from the agenda");
  });

  it("moves focus into the source box when the private editor opens", async () => {
    liveStore.set({ link: "down" });
    select();
    await editOp().start();
    assert.equal(editStore().get().open, true);
    assert.ok(focusedSource > 0, "opening the editor focuses the source box");
  });

  it("keeps the save announcement and returns focus to the edit button", async () => {
    liveStore.set({ link: "down" });
    select();
    await editOp().start();
    editOp().setText("Demo changed body");
    await editOp().backfill();
    const st = editStore().get();
    assert.equal(st.open, false);
    assert.equal(st.noteFor, "demo-focus");
    assert.ok(st.note.some((line) => line.includes("저장 완료")), "the save announcement stays");
    assert.ok(focusedEdit > 0, "saving returns focus to the edit button");
  });

  it("announces the cancel and returns focus to the edit button", async () => {
    liveStore.set({ link: "down" });
    select();
    await editOp().start();
    editOp().setText("Demo changed body");
    editOp().cancel();
    const tick = () => new Promise((resolve) => setTimeout(resolve, 0));
    await tick();
    while (confirmPending()) await tick();
    assert.deepEqual(confirmAsks, ["편집을 닫을까요?"], "discarding changes is asked first");
    const st = editStore().get();
    assert.equal(st.open, false);
    assert.equal(st.noteFor, "demo-focus");
    assert.ok(st.note.some((line) => line.includes("취소")), "the cancel is announced");
    assert.ok(focusedEdit > 0, "cancel returns focus to the edit button");
  });

  it("focuses the source box when a delayed seed arrives after the retry window", async () => {
    select();
    await editOp().start();
    __editTest.handle({ t: "edit.state", sid: "demo-focus", base: 1, updates: [], seed: false,
      join: __editTest.admission().join, room: "room-wait" });
    assert.equal(editStore().get().busy, true);
    for (let i = 0; i < 3; i += 1) timers.splice(0).forEach((fn) => fn());
    assert.equal(focusedSource, 0, "a disabled box takes no focus");
    __editTest.handle({ t: "edit.update", sid: "demo-focus", u: toB64(Y.encodeStateAsUpdate(new Y.Doc())), seq: 1, join: __editTest.admission().join, room: "room-wait" });
    assert.equal(editStore().get().busy, false);
    timers.splice(0).forEach((fn) => fn());
    assert.ok(focusedSource > 0, "the box takes focus once it is enabled");
  });

  describe("Escape while editing", () => {
    const press = (init: Record<string, unknown> = {}) => {
      const ev = { key: "Escape", isComposing: false, keyCode: 27, defaultPrevented: false,
        preventDefault() { this.defaultPrevented = true; }, ...init };
      keyListeners.forEach((fn) => fn(ev));
    };
    it("cancels from anywhere in the page, not only inside the editor", async () => {
      liveStore.set({ link: "down" });
      select();
      await editOp().start();
      const stop = watchEscapeCancel();
      press();
      assert.equal(editStore().get().open, false);
      assert.ok(focusedEdit > 0);
      stop();
      assert.equal(keyListeners.length, 0);
    });
    it("ignores composition, handled events and other keys", async () => {
      liveStore.set({ link: "down" });
      select();
      await editOp().start();
      const stop = watchEscapeCancel();
      press({ isComposing: true });
      press({ keyCode: 229 });
      press({ defaultPrevented: true });
      press({ key: "Enter" });
      assert.equal(editStore().get().open, true);
      stop();
    });
  });
});
