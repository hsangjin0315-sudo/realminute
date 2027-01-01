import assert from "node:assert/strict";
import { afterEach, beforeEach, describe, it, mock } from "node:test";

import { noteInfoServers, unitsOf } from "../note/info-sync-fake.ts";
import { memoLinesOn, memoRead } from "../note/memo-sync-fake.ts";

const PREPARED = "example-new-796";
const keys = ["window", "navigator", "localStorage", "document", "HTMLTextAreaElement", "HTMLInputElement", "location", "history", "sessionStorage"] as const;
const original = keys.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));
const settle = async (n = 15) => { for (let i = 0; i < n; i++) await new Promise((r) => setTimeout(r, 2)); };

let holdPrepare: Promise<void> | null;
let holdInputs: Promise<void> | null;
let prepareBodies: Record<string, any>[];
let infos: ReturnType<typeof noteInfoServers>;
let server: { title: string; memo: { id: string; text: string }[] };

beforeEach(() => {
  holdPrepare = null;
  holdInputs = null;
  prepareBodies = [];
  server = { title: "", memo: [] };
  infos = noteInfoServers(() => unitsOf({ title: server.title }));
  const storage = new Map<string, string>();
  for (const [key, value] of Object.entries({
    window: {
      setTimeout: (fn: () => void, ms = 0) => (ms >= 5000 ? 0 : setTimeout(fn, 0)),
      clearTimeout: (id: unknown) => clearTimeout(id as never), setInterval: () => 0, clearInterval() {},
      addEventListener() {}, removeEventListener() {}, confirm: () => false,
    },
    navigator: { onLine: true },
    localStorage: { getItem: (k: string) => storage.get(k) ?? null, setItem: (k: string, v: string) => { storage.set(k, v); }, removeItem: (k: string) => { storage.delete(k); }, get length() { return storage.size; }, key: (i: number) => [...storage.keys()][i] ?? null },
    sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    document: { activeElement: null, visibilityState: "visible", getElementById: () => null, addEventListener() {}, removeEventListener() {} },
    location: { protocol: "https:", host: "realminute.example", hash: "", pathname: "/", search: "" },
    history: { replaceState() {} },
    HTMLTextAreaElement: class {}, HTMLInputElement: class {},
  })) Object.defineProperty(globalThis, key, { configurable: true, value });
  mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
    const u = new URL(url, "http://localhost");
    const body = typeof init?.body === "string" ? JSON.parse(init.body) : null;
    if (u.pathname.endsWith("/start") && body?.prepare) {
      prepareBodies.push(body);
      if (typeof body.title === "string") server.title = body.title;
      if (Array.isArray(body.memo_blocks)) server.memo = body.memo_blocks;
      await holdPrepare;
      return Response.json({ ok: true, session_id: PREPARED, session: { session_id: PREPARED, note_revision: "" } });
    }
    if (u.pathname.endsWith("/session")) return Response.json({ ok: true, session: { session_id: PREPARED, status: "preparing", title: server.title, note_revision: "" } });
    if (u.pathname.endsWith("/inputs")) {
      await holdInputs;
      return Response.json({ ok: true, memo_blocks: server.memo, ...memoRead(server.memo), participants_text: "", ...infos.inputs(PREPARED) });
    }
    if (u.pathname.endsWith("/memo") && body) {
      const saved = infos.memo(body);
      if (saved) return Response.json(saved);
      if (body.memo_lines) {
        const out = memoLinesOn(server.memo, body);
        server.memo = out.blocks;
        return Response.json(out.data, { status: out.status });
      }
      if (typeof body.title === "string") server.title = body.title;
    }
    return Response.json({ ok: true });
  });
});

afterEach(() => {
  mock.restoreAll();
  keys.forEach((key, index) => {
    const descriptor = original[index];
    if (descriptor) Object.defineProperty(globalThis, key, descriptor);
    else Reflect.deleteProperty(globalThis, key);
  });
});

async function screen() {
  const { liveStore } = await import("../../lib/live.ts");
  const { reg } = await import("../../registry.ts");
  const flow = await import("./flow.ts");
  const { flowStore } = await import("./flow-store.ts");
  const { pastStore } = await import("../past/past-store.ts");
  const notes = await import("../note/note-store.ts");
  const local = await import("../note/local-note.ts");
  reg.wsPast = { sid: () => null, bind() {}, reveal() {}, hide() {}, onStageChange() {}, async refreshChat() {}, async refreshDoc() {}, async refreshWikiStatus() {} };
  pastStore.subscribe(() => {
    const st = pastStore.get();
    if (st.localView) { void notes.bindLocal(); return; }
    if (st.selected && notes.noteStore.get().sid !== st.selected.session_id) void notes.bindNote(st.selected, []);
  });
  return { liveStore, flow, flowStore, pastStore, notes, local };
}

describe("「+ 새 회의」 opens one meeting note (#796)", () => {
  it("the memo stays disabled until the meeting has an id and its inputs, then the same note opens", async () => {
    const { liveStore, flow, flowStore, pastStore, notes } = await screen();
    liveStore.set({ link: "up" });
    flowStore.set({ preparedSid: null, isRecording: false });
    let releasePrepare!: () => void;
    holdPrepare = new Promise((r) => { releasePrepare = r; });
    let releaseInputs!: () => void;
    holdInputs = new Promise((r) => { releaseInputs = r; });
    const opening = flow.newMeeting();
    await settle();
    assert.equal(flowStore.get().creating, true, "the screen says the meeting is being made");
    assert.equal(notes.noteStore.get().loaded && notes.noteStore.get().sid === PREPARED, false);
    releasePrepare();
    await settle();
    assert.equal(pastStore.get().viewSid, PREPARED, "the prepared meeting's own note opens");
    assert.equal(notes.noteStore.get().sid, PREPARED);
    assert.equal(notes.noteStore.get().loaded, false, "input waits for the saved inputs");
    releaseInputs();
    await opening;
    await settle();
    assert.equal(notes.noteStore.get().loaded, true);
    assert.equal(flowStore.get().creating, false);
    assert.deepEqual(flow.device(), { at: "meeting", sid: PREPARED, phase: "preparing", backupOf: null });
  });

  it("nothing typed on the device note is lost when the meeting server comes back", async () => {
    const { liveStore, flow, flowStore, pastStore, notes, local } = await screen();
    await notes.bindNote(null, []);
    flowStore.set({ preparedSid: null, isRecording: false });
    local.clearLocalNote();
    liveStore.set({ link: "down" });
    await flow.newMeeting();
    await settle();
    assert.equal(pastStore.get().localView, true, "without the meeting server the device note opens");
    notes.setNoteInfo({ title: "Example offline title" });
    notes.noteMemo.updateText(notes.noteStore.get().blocks[0].id, "Example first line");
    liveStore.set({ link: "up" });
    let releasePrepare!: () => void;
    holdPrepare = new Promise((r) => { releasePrepare = r; });
    const upload = (async () => { const { ensurePrepared } = await import("./prepared.ts"); return ensurePrepared(); })();
    await settle();
    assert.equal(prepareBodies.at(-1)?.title, "Example offline title", "the prepare request carries the device note");
    const second = notes.noteMemo.split(notes.noteStore.get().blocks[0].id) ?? notes.noteStore.get().blocks[1].id;
    notes.noteMemo.updateText(second, "Example line typed while the request was out");
    releasePrepare();
    assert.equal(await upload, PREPARED);
    await settle();
    const texts = server.memo.map((b) => b.text);
    assert.ok(texts.includes("Example first line"));
    assert.ok(texts.includes("Example line typed while the request was out"), "a line typed during the request is merged in");
    assert.equal(local.readLocalNote(), null);
  });
});
