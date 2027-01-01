import assert from "node:assert/strict";
import { afterEach, beforeEach, describe, it } from "node:test";

const keys = ["window", "navigator", "localStorage", "document", "HTMLTextAreaElement", "HTMLInputElement", "location", "history", "sessionStorage"] as const;
const original = keys.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));
const originalFetch = globalThis.fetch;
const settle = async (n = 15) => { for (let i = 0; i < n; i++) await new Promise((r) => setTimeout(r, 2)); };

let timers: Array<() => void> = [];
let titleEl: { disabled: boolean; focused: number; focus(): void };
let panelEl: { focused: number; focus(): void };
let titlePresent = true;
let gates = new Map<string, () => void>();

function session(id: string) {
  return { session_id: id, title: `Example ${id}`, status: "completed", status_bucket: "active" };
}

beforeEach(() => {
  timers = [];
  gates = new Map();
  titlePresent = true;
  titleEl = { disabled: false, focused: 0, focus() { this.focused += 1; } };
  panelEl = { focused: 0, focus() { this.focused += 1; } };
  const storage = new Map<string, string>();
  for (const [key, value] of Object.entries({
    window: {
      setTimeout: (fn: () => void) => { timers.push(fn); return timers.length; },
      clearTimeout() {}, setInterval: () => 0, clearInterval() {},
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
  globalThis.fetch = (async (url: unknown) => {
    const u = new URL(String(url), "http://localhost");
    if (u.pathname.endsWith("/session")) {
      const id = u.searchParams.get("id") ?? "s";
      if (gates.has(id)) await new Promise<void>((r) => gates.set(id, r as unknown as () => void));
      return Response.json({ ok: true, session: session(id) });
    }
    return Response.json({ ok: true });
  }) as typeof fetch;
});

afterEach(() => {
  globalThis.fetch = originalFetch;
  keys.forEach((key, index) => {
    const descriptor = original[index];
    if (descriptor) Object.defineProperty(globalThis, key, descriptor);
    else Reflect.deleteProperty(globalThis, key);
  });
});

async function screen() {
  const past = await import("./past-store.ts");
  const announce = await import("./note-announce.ts");
  const { reg } = await import("../../registry.ts");
  reg.wsPast = { sid: () => null, bind() {}, reveal() {}, hide() {}, onStageChange() {}, async refreshChat() {}, async refreshDoc() {}, async refreshWikiStatus() {} };
  past.pastStore.set({
    viewSid: null, selected: null, sessions: [], total: 0, detailError: "", detailRetry: null,
    trashedSid: null, restoreOffer: null, mobileView: "list", localView: false, loading: false,
    listStatus: "", listStale: false,
  });
  announce.__resetNoteFocusForTest();
  return { past, announce };
}

function drain(): void {
  for (const run of timers.splice(0)) run();
}

describe("opening a note announces it and moves focus into it", () => {
  it("opening a meeting announces its title and owes focus to the note", async () => {
    const { past, announce } = await screen();
    await past.openDetail("s-open");
    assert.match(announce.noteAnnounce.get().text, /Example s-open/);
    const pending = announce.noteFocus.get().pending;
    assert.equal(pending?.key, "s-open");
    assert.equal(announce.takeNoteFocus("s-open", pending?.id), true);
    announce.focusNoteTitle(pending?.current ?? (() => false));
    assert.equal(titleEl.focused, 1);
    assert.equal(announce.takeNoteFocus("s-open", pending?.id), false);
  });

  it("focus waits while the title field is disabled, then moves into it", async () => {
    const { announce } = await screen();
    titleEl.disabled = true;
    announce.oweNoteFocus("s-wait", () => true);
    const pending = announce.noteFocus.get().pending;
    assert.equal(announce.takeNoteFocus("s-wait", pending?.id), true);
    announce.focusNoteTitle(pending?.current ?? (() => false));
    assert.equal(titleEl.focused, 0);
    assert.equal(timers.length, 1);
    titleEl.disabled = false;
    drain();
    assert.equal(titleEl.focused, 1);
    assert.equal(timers.length, 0);
  });

  it("focus falls back to the note section when there is no title field", async () => {
    const { announce } = await screen();
    titlePresent = false;
    announce.focusNoteTitle(() => true);
    assert.equal(panelEl.focused, 1);
  });

  it("a superseded opening neither announces nor keeps focus", async () => {
    const { past, announce } = await screen();
    gates.set("s-old", () => {});
    const first = past.openDetail("s-old");
    await past.openDetail("s-new");
    assert.match(announce.noteAnnounce.get().text, /Example s-new/);
    gates.get("s-old")?.();
    await first;
    await settle();
    assert.match(announce.noteAnnounce.get().text, /Example s-new/);
    assert.equal(announce.noteFocus.get().pending?.key, "s-new");
  });

  it("preparing a fresh note announces it and owes focus to it", async () => {
    const { past, announce } = await screen();
    await past.openLocal();
    assert.equal(announce.noteAnnounce.get().text, "새 회의 노트를 열었습니다. 제목 입력칸으로 이동했습니다.");
    assert.equal(announce.noteFocus.get().pending?.key, "local");
  });

  it("starting a new meeting announces the fresh note", async () => {
    const { announce } = await screen();
    const flow = await import("../new/flow.ts");
    const { flowStore } = await import("../new/flow-store.ts");
    flowStore.set({ preparedSid: null, isRecording: false });
    await flow.newMeeting();
    await settle();
    assert.equal(announce.noteAnnounce.get().text, "새 회의 노트를 열었습니다. 제목 입력칸으로 이동했습니다.");
    assert.equal(announce.noteFocus.get().pending?.key, "local");
  });
});
