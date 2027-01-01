// Deterministic admission, draft and deferred-callback regressions; all text is synthetic.
import assert from "node:assert/strict";
import { after, afterEach, beforeEach, describe, it, mock } from "node:test";
import * as Y from "yjs";
import { liveStore, startLive } from "../../lib/live.ts";
import { draftKey } from "./backfill.ts";
import { openShared, toB64 } from "./coedit-core.ts";
import { __editTest, editOp, editStore, setComposing } from "./edit-store.ts";
import { wsStore } from "./workspace-store.ts";
import { savedInfoDraft } from "./info-adapter.ts";
import { splitMinutesHeader } from "./minutes-split.ts";
import { bindNote, handOffNote, noteStore } from "../note/note-store.ts";
import { noteInfoServers, unitsOf } from "../note/info-sync-fake.ts";
import { memoRead } from "../note/memo-sync-fake.ts";

const globals = globalThis as unknown as Record<string, unknown>;
const descriptors = new Map<string, PropertyDescriptor | undefined>(["window", "document", "localStorage", "WebSocket", "location"].map(
  (key) => [key, Object.getOwnPropertyDescriptor(globalThis, key)],
));
const initialWorkspace = structuredClone(wsStore().get());
const initialLive = structuredClone(liveStore.get());
let drafts: Map<string, string>;
let callbacks: (() => void)[];
let posted: Record<string, unknown>[];
let pagehide: (() => void) | undefined;
let savedText = "Demo newly saved minutes";
let savedVersion = 2;
const canonicalInfo = { title: "Demo current title", meeting_date: "2026-10-18", meeting_time: "14:00~15:00",
  venue: "Demo current venue", participants_text: "Demo group: Current editor", agenda: "Demo current agenda", project: "Demo current project" };

function editInfo(): void {
  const info = savedInfoDraft(canonicalInfo)!;
  editStore().set({ info: { ...info }, infoBase: { ...info } });
}

class Socket {
  static OPEN = 1;
  static CONNECTING = 0;
  readyState = 1;
  send(_message: string): void {}
}
function select(sid = "demo-reset", text = "Demo original minutes", version = 1): void {
  wsStore().set({ sid, currentMinutesRaw: text, currentVersion: version });
}
function state(room: string, updates: string[] = [], base = 1, seed = true): Record<string, any> {
  return { t: "edit.state", sid: wsStore().get().sid, base, seed, updates, seq: 0,
    join: __editTest.admission().join, room };
}
function frame(t: string, extra: Record<string, unknown> = {}): Record<string, any> {
  return { t, sid: wsStore().get().sid, ...__editTest.admission(), ...extra };
}
const settled = () => new Promise<void>((resolve) => setImmediate(resolve));
function values(): string[] { return [...drafts.values()]; }
async function open(): Promise<void> {
  select();
  await editOp().start();
  __editTest.handle(state("room-old"));
}

describe("plain-save reset admission and explicit shared recovery (#322)", () => {
  beforeEach(() => {
    callbacks = [];
    drafts = new Map();
    posted = [];
    savedText = "Demo newly saved minutes";
    savedVersion = 2;
    globals.window = {
      setTimeout: (callback: () => void) => { callbacks.push(callback); return callbacks.length; },
      clearTimeout: () => {},
      addEventListener: (type: string, callback: () => void) => { if (type === "pagehide") pagehide = callback; },
      confirm: () => true,
      requestAnimationFrame: () => 1,
    };
    globals.document = { getElementById: () => null, addEventListener: () => {} };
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
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      if (String(url).endsWith("/minutes/edit")) {
        posted.push(JSON.parse(String(init?.body)));
        return Response.json({ ok: true, version: savedVersion + 1, base_version: savedVersion, hwpx: [] });
      }
      if (String(url).includes("/minutes?")) return Response.json({ ok: true, minutes: savedText, version: savedVersion, info: canonicalInfo });
      return Response.json({ ok: true, html: "<p>Demo preview</p>", errors: [], renders: [] });
    });
  });
  afterEach(() => {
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

  for (const raw of ["", "Demo headingless", " \n\nDemo 🧪 body  \n", "##\n\nDemo unfinished 🧪"]) {
    it(`keeps exact immutable archive text independently of private canonicalization: ${JSON.stringify(raw)}`, async () => {
      await open();
      const archive = new Y.Doc();
      archive.getText("minutes").insert(0, raw);
      __editTest.handle({ ...state("room-old"), recoveries: [{
        id: "edit-1-abcdef", base: 1, updates: [toB64(Y.encodeStateAsUpdate(archive))], saved_text: "Demo saved source",
      }] });
      archive.destroy();
      const key = `${draftKey("demo-reset", 1)}:copy:shared-edit-1-abcdef`;
      await editOp().recoverDraft(key);
      assert.equal(editStore().get().shared, false);
      assert.equal(editStore().get().archiveReview?.text, raw);
      assert.equal(editStore().get().text, savedText);
      await editOp().backfill();
      assert.equal(posted.length, 0);
      editOp().applyArchive();
      assert.equal(editStore().get().archiveReview?.text, raw);
      editOp().setText("Demo reviewed private body");
      await editOp().backfill();
      assert.equal(posted.length, 1);
      assert.equal(posted[0].shared_edit, false);
      assert.equal(drafts.get(key), raw);
      assert.equal(drafts.get(`${key}:raw`), raw);
    });
  }

  for (const quota of [false, true]) {
    it(`keeps occupied archive body/raw pairs visible when import quota fails=${quota}`, async () => {
      await open();
      const key = `${draftKey("demo-reset", 1)}:copy:shared-edit-1-abcdef`;
      drafts.set(key, "Demo independent private body");
      drafts.set(`${key}:raw`, "Demo independent raw source");
      if (quota) mock.method(localStorage, "setItem", () => { throw new Error("Demo quota"); });
      const raw = " \nDemo archived 🧪\n";
      const doc = new Y.Doc();
      doc.getText("minutes").insert(0, raw);
      __editTest.handle({ ...state("room-old"), recoveries: [{ id: "edit-1-abcdef", base: 1,
        updates: [toB64(Y.encodeStateAsUpdate(doc))], saved_text: "Demo saved source" }] });
      doc.destroy();
      assert.equal(drafts.get(key), "Demo independent private body");
      assert.equal(drafts.get(`${key}:raw`), "Demo independent raw source");
      const copies = editStore().get().sharedDrafts;
      assert.ok(copies.some(copy => copy.key === key));
      assert.ok(copies.every(copy => !copy.key.endsWith(":raw")));
      const copy = copies.find(copy => copy.key.startsWith(key + "-"));
      assert.ok(copy);
      assert.equal(!!copy.temporary, quota);
      await editOp().recoverDraft(copy.key);
      assert.equal(editStore().get().archiveReview?.text, raw);
      await editOp().recoverDraft(key);
      assert.equal(editStore().get().archiveReview?.text, "Demo independent raw source");
      assert.equal(drafts.get(key), "Demo independent private body");
    });
  }

  it("retains info-only edits on reset but reviews them beside the latest canonical info", async () => {
    await open();
    editInfo();
    const oldGeneration = editStore().get().generation;
    editOp().setInfo({ title: "Demo unsaved title", venue: "Demo unsaved venue" });
    __editTest.handle(frame("edit.reset", { version: 2 }));
    await settled();
    __editTest.handle(state("room-fresh", [], 2));
    editOp().setInfo({ title: "Demo stale title event" }, oldGeneration);
    assert.equal(editStore().get().info?.title, canonicalInfo.title);
    const key = editStore().get().sharedDrafts.find((d) => drafts.has(`${d.key}:info`))!.key;
    await editOp().recoverDraft(key);
    assert.deepEqual(editStore().get().recoveredInfo, { title: "Demo unsaved title", venue: "Demo unsaved venue" });
    assert.equal(editStore().get().info?.title, canonicalInfo.title);
    assert.equal(posted.length, 0);
    await editOp().backfill();
    assert.equal(posted[0].info, undefined, "body recovery alone never sends the old info");
    assert.equal(posted[0].shared_edit, false);
    assert.ok(drafts.has(`${key}:info`), "unapplied info remains an explicit recovery choice");
  });

  it("applies only explicitly selected retained fields and sends one combined private save", async () => {
    await open();
    editInfo();
    editOp().setInfo({ venue: "Demo retained venue", participantsText: "Demo group: Retained editor" });
    __editTest.handle(frame("edit.reset", { version: 2 }));
    await settled();
    __editTest.handle(state("room-fresh", [], 2));
    const key = editStore().get().sharedDrafts.find((d) => drafts.has(`${d.key}:info`))!.key;
    await editOp().recoverDraft(key);
    editOp().restoreInfo();
    editOp().setText("Demo reviewed body");
    await editOp().backfill();
    assert.equal(posted.length, 1);
    assert.deepEqual(posted[0].info, { venue: "Demo retained venue", participants_text: "Demo group: Retained editor" });
    assert.equal(posted[0].minutes, "Demo reviewed body");
    assert.equal(posted[0].shared_edit, false);
    assert.equal(posted[0].base_version, 2);
    assert.equal(drafts.has(key), false);
    assert.equal(drafts.has(`${key}:info`), false);
  });

  for (const boundary of ["closed", "cancel", "pagehide", "navigation"]) {
    it(`preserves unsaved info across ${boundary} without replacing an independent private draft`, async () => {
      await open();
      editInfo();
      editOp().setInfo({ agenda: "Demo unsaved agenda" });
      const privateKey = draftKey("demo-reset", 1);
      drafts.set(privateKey, "Demo independent private body");
      if (boundary === "closed") __editTest.handle({ t: "closed" });
      else if (boundary === "cancel") editOp().cancel();
      else if (boundary === "pagehide") pagehide!();
      else select("demo-other");
      assert.equal(drafts.get(privateKey), "Demo independent private body");
      assert.ok([...drafts].some(([key, value]) => key.endsWith(":info") && JSON.parse(value).agenda === "Demo unsaved agenda"));
      assert.equal(posted.length, 0);
    });
  }

  it("retains info-only private edits on navigation and requires an explicit review on return", async () => {
    liveStore.set({ link: "connecting" });
    select();
    await editOp().start();
    editInfo();
    editOp().setInfo({ venue: "Demo private unsaved venue" });
    select("demo-other");
    select();
    await editOp().start();
    assert.equal(editStore().get().info?.venue, "");
    const key = editStore().get().sharedDrafts.find((d) => drafts.has(`${d.key}:info`))!.key;
    await editOp().recoverDraft(key);
    assert.equal(editStore().get().info?.venue, canonicalInfo.venue);
    assert.equal(editStore().get().recoveredInfo?.venue, "Demo private unsaved venue");
    assert.equal(posted.length, 0);
  });

  it("keeps the body textarea and its cursor separate from the full shared Markdown", async () => {
    const original = "# Demo title\n\n2026-10-18. Demo issuer;\n\n## 회의 개요\n- 장소: Demo room\n- 참석자:\n  - Demo group: Editor\n- 목적: Demo purpose\n\n## Decisions\n- Demo decision\n";
    const peer = openShared([], true, original).doc;
    select("demo-reset", original);
    await editOp().start();
    __editTest.handle(state("room-old", [toB64(Y.encodeStateAsUpdate(peer))], 1, false));
    const body = splitMinutesHeader(original).body;
    const cursor = body.indexOf("decision") + 3;
    const textarea = { value: body, selectionStart: cursor, selectionEnd: cursor,
      setSelectionRange(start: number, end: number) { this.selectionStart = start; this.selectionEnd = end; } };
    globals.document = { getElementById: () => textarea, activeElement: textarea };
    peer.getText("minutes").insert(original.indexOf("Demo decision"), "Reviewed ");
    __editTest.handle(frame("edit.update", { seq: 1, u: toB64(Y.encodeStateAsUpdate(peer)) }));
    assert.equal(textarea.value, splitMinutesHeader(peer.getText("minutes").toString()).body);
    assert.equal(textarea.selectionStart, cursor + "Reviewed ".length);
    assert.ok(!textarea.value.includes("# Demo title") && !textarea.value.includes("Demo room"));
    textarea.value += "Demo unfinished composition";
    pagehide!();
    assert.ok(values().some((text) => text.startsWith("# Demo title") && text.endsWith("Demo unfinished composition")));
    peer.destroy();
  });

  for (const outcome of ["saved", "unchanged", "same-info", "missing-info", "failed"] as const) {
    it(`applies canonical participant info only after a successful save: ${outcome}`, async () => {
      const raw = "Demo group: Editor A\n\n  Demo team: Editor B";
      const canonical = "Demo group: Editor A\nDemo team: Editor B";
      const previousFetch = globalThis.fetch;
      const infos = noteInfoServers(() => unitsOf({ title: canonicalInfo.title }, canonicalInfo.participants_text));
      mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
        if (String(url).includes("/inputs?")) {
          return Response.json({ ok: true, ...(String(url).includes("part=info") ? {} : { memo_blocks: [], ...memoRead([]), participants_text: canonicalInfo.participants_text }), ...infos.inputs("demo-reset") });
        }
        if (String(url).endsWith("/minutes/edit")) {
          posted.push(JSON.parse(String(init?.body)));
          if (outcome === "failed") return Response.json({ ok: false, error: "Demo save failed" }, { status: 500 });
          infos.of("demo-reset").outside("participants", { text: canonical, status: "" });
          return Response.json({ ok: true, version: 3, base_version: 2, unchanged: outcome === "unchanged",
            info_changed: outcome !== "same-info", info_fields: outcome === "same-info" ? [] : ["participants_text"],
            ...(outcome === "missing-info" ? {} : { info: { ...canonicalInfo, participants_text: canonical } }) });
        }
        return previousFetch(url, init);
      });
      await bindNote({ session_id: "demo-reset", title: canonicalInfo.title, status: "completed" }, []);
      try {
        await open();
        editInfo();
        editOp().setInfo({ participantsText: raw });
        await editOp().backfill();
        for (let i = 0; i < 5; i++) await settled();
        assert.equal(posted.length, 1);
        assert.deepEqual(posted[0].info, { participants_text: raw });
        if (outcome === "saved" || outcome === "unchanged" || outcome === "same-info") {
          assert.equal(noteStore.get().info.participantsText, canonical);
          assert.deepEqual((await handOffNote("demo-reset")).changed, []);
        } else {
          assert.equal(noteStore.get().info.participantsText, canonicalInfo.participants_text);
          if (outcome === "failed") assert.equal(editStore().get().open, true);
          else assert.ok(editStore().get().note.some((line) => line.includes("저장은 완료됐지만")));
        }
      } finally {
        await bindNote(null, []);
      }
    });
  }

  it("rebases a 409 onto canonical info while retaining the local fields for explicit application", async () => {
    await open();
    editInfo();
    editOp().setInfo({ venue: "Demo pending venue" });
    editOp().setText("Demo local body");
    mock.method(globalThis, "fetch", async (url: string) => String(url).endsWith("/minutes/edit")
      ? Response.json({ ok: false, current_version: 2, current_minutes: savedText,
        current_info: { ...canonicalInfo, venue: "Demo peer saved venue" } }, { status: 409 })
      : Response.json({ ok: true }));
    await editOp().backfill();
    assert.equal(editStore().get().base, 2);
    assert.equal(editStore().get().info?.venue, "Demo peer saved venue");
    assert.equal(editStore().get().recoveredInfo?.venue, "Demo pending venue");
    assert.equal(editStore().get().text, "Demo local body");
  });

  it("does not echo stale untouched info after a peer advances the shared base", async () => {
    await open();
    editInfo();
    editOp().setInfo({ venue: "Demo local venue" });
    __editTest.handle(frame("edit.saved", { version: 2, by: "Demo peer" }));
    await editOp().backfill();
    assert.equal(posted[0].base_version, 2);
    assert.equal(posted[0].shared_edit, true);
    assert.deepEqual(posted[0].info, { venue: "Demo local venue" });
  });

  it("keeps local composition, held peer updates and independent private drafts before resetting", async () => {
    await open();
    editOp().setText("Demo local composition");
    const local = editStore().get().text;
    const peer = openShared([], true, "Demo peer archive").doc;
    setComposing(true);
    __editTest.handle(frame("edit.update", { seq: 1, u: toB64(Y.encodeStateAsUpdate(peer)) }));
    const oldFrame = frame("edit.update", { seq: 2, u: toB64(Y.encodeStateAsUpdate(peer)) });
    const oldInputGeneration = editStore().get().generation;
    const privateKey = draftKey("demo-reset", 1);
    drafts.set(privateKey, "Demo independent private draft");
    const reset = frame("edit.reset", { version: 2 });
    __editTest.handle(reset);
    await settled();
    assert.equal(drafts.get(privateKey), "Demo independent private draft");
    assert.ok(values().includes(local));
    assert.ok(values().some((text) => text.includes("Demo peer archive")));
    __editTest.handle(state("room-fresh", [], 2));
    assert.equal(editStore().get().text, savedText);
    assert.ok(editStore().get().sharedDrafts.length >= 2);
    __editTest.handle(oldFrame);
    __editTest.handle(reset);
    editOp().setText("Demo stale textarea event", oldInputGeneration);
    setComposing(false, oldInputGeneration);
    for (const callback of callbacks.splice(0)) callback();
    assert.equal(editStore().get().text, savedText);
    assert.equal(editStore().get().base, 2);
    assert.equal(posted.length, 0);
    peer.destroy();
  });

  it("keeps unacknowledged local input on pagehide before the socket disappears", async () => {
    await open();
    editOp().setText("Demo unacknowledged tab-close input");
    assert.ok(pagehide);
    pagehide();
    assert.ok(values().includes("Demo unacknowledged tab-close input"));
  });

  it("opens a log-only archive as an explicit private comparison without publishing it to current peers", async () => {
    const archived = openShared([], true, "Demo peer A\nDemo peer B").doc;
    select("demo-reset", savedText, 2);
    await editOp().start();
    __editTest.handle({ ...state("room-fresh", [], 2), recoveries: [
      { id: "edit-1", base: 1, updates: [toB64(Y.encodeStateAsUpdate(archived))] },
    ] });
    assert.equal(editStore().get().text, savedText);
    assert.equal(__editTest.text(), savedText);
    assert.equal(editStore().get().shared, true);
    const key = editStore().get().sharedDrafts[0].key;
    assert.equal(drafts.get(key), "Demo peer A\nDemo peer B");
    await editOp().recoverDraft(key);
    assert.equal(__editTest.text(), null);
    assert.equal(editStore().get().shared, false);
    assert.equal(editStore().get().original, savedText);
    assert.equal(editStore().get().text, "Demo peer A\nDemo peer B");
    assert.equal(editStore().get().rebasedFrom, 1);
    assert.equal(posted.length, 0, "review alone never saves the archived draft");
    await editOp().backfill();
    assert.equal(posted[0].shared_edit, false);
    assert.equal(posted[0].base_version, 2);
    assert.equal(posted[0].minutes, "Demo peer A\nDemo peer B");
    archived.destroy();
  });

  it("rejects old state, early queued updates and delayed saves across close/reopen and A-B-A", async () => {
    await open();
    editOp().setText("Demo A retained shared text");
    const oldState = state("room-old");
    const old = frame("edit.saved", { version: 99 });
    editOp().cancel();
    await editOp().start();
    const currentJoin = __editTest.admission().join;
    __editTest.handle(oldState);
    __editTest.handle(old);
    assert.equal(__editTest.text(), null);
    const peer = openShared([], true, "Demo retired queued text").doc;
    __editTest.handle({ ...old, t: "edit.update", seq: 400, u: toB64(Y.encodeStateAsUpdate(peer)) });
    __editTest.handle(state("room-old"));
    assert.equal(__editTest.admission().join, currentJoin);
    assert.equal(editStore().get().base, 1);
    select("demo-other", "Demo B text");
    await editOp().start();
    __editTest.handle(state("room-b"));
    select();
    await editOp().start();
    __editTest.handle(oldState);
    __editTest.handle(state("room-old"));
    __editTest.handle(old);
    assert.equal(editStore().get().base, 1);
    assert.equal(editStore().get().text, "Demo original minutes");
    assert.ok(values().includes("Demo A retained shared text"));
    peer.destroy();
  });

  it("queues a current admission's early relay but rejects an old admission before the first state", async () => {
    select();
    await editOp().start();
    const join = __editTest.admission().join;
    const current = openShared([], true, "Demo current peer seed").doc;
    const stale = openShared([], true, "Demo stale peer seed").doc;
    __editTest.handle({ t: "edit.update", sid: "demo-reset", join: "retired", room: "retired-room",
      seq: 0, u: toB64(Y.encodeStateAsUpdate(stale)) });
    __editTest.handle({ t: "edit.update", sid: "demo-reset", join, room: "current-room",
      seq: 0, u: toB64(Y.encodeStateAsUpdate(current)) });
    __editTest.handle(state("current-room", [], 1, false));
    assert.equal(editStore().get().text, "Demo current peer seed");
    assert.equal(editStore().get().busy, false);
    current.destroy();
    stale.destroy();
  });

  it("retains offline text but never republishes the old document into a changed room on reconnect", async () => {
    await open();
    editOp().setText("Demo unsent local text");
    const old = frame("edit.saved", { version: 99 });
    __editTest.handle({ t: "closed" });
    __editTest.handle({ t: "hello" });
    __editTest.handle({ ...state("room-fresh", [], 2) });
    await settled();
    assert.ok(values().includes("Demo unsent local text"));
    __editTest.handle(old);
    __editTest.handle(state("room-fresh", [], 2));
    assert.equal(editStore().get().text, savedText);
    assert.equal(__editTest.text(), savedText);
    assert.equal(editStore().get().base, 2);
  });

  it("ignores pending save, preview and composition callbacks after a reset opens a newer version", async () => {
    await open();
    editOp().setText("Demo pending old save");
    let resolveSave!: (response: Response) => void;
    let resolvePreview!: (response: Response) => void;
    const save = new Promise<Response>((resolve) => { resolveSave = resolve; });
    const preview = new Promise<Response>((resolve) => { resolvePreview = resolve; });
    let firstPreview = true;
    mock.method(globalThis, "fetch", async (url: string) => {
      if (String(url).endsWith("/minutes/edit")) return save;
      if (String(url).endsWith("/minutes/preview")) {
        if (firstPreview) { firstPreview = false; return preview; }
        return Response.json({ ok: true, html: "<p>Demo current preview</p>", errors: [] });
      }
      return Response.json({ ok: true, minutes: savedText, version: savedVersion });
    });
    const pendingSave = editOp().backfill();
    const pendingPreview = editOp().refreshPreview();
    __editTest.handle(frame("edit.reset", { version: 2 }));
    await settled();
    __editTest.handle(state("room-fresh", [], 2));
    resolveSave(Response.json({ ok: true, version: 2, base_version: 1, hwpx: [] }));
    resolvePreview(Response.json({ ok: true, html: "<p>Demo old preview</p>", errors: ["Demo old error"] }));
    await Promise.all([pendingSave, pendingPreview]);
    assert.equal(editStore().get().open, true);
    assert.equal(editStore().get().text, savedText);
    assert.equal(editStore().get().base, 2);
    assert.deepEqual(editStore().get().errors, []);
    assert.ok(values().includes("Demo pending old save"));
  });

  function markdown(title: string, venue: string, body: string): string {
    return `# ${title}\n\n2026-10-18. Demo issuer;\n\n## 회의 개요\n- 목적: Demo purpose\n- 장소: ${venue}\n\n## Decisions\n- ${body}\n`;
  }

  for (const path of ["automatic", "explicit", "conflict", "peer", "reconnect"]) {
    it(`keeps the winning hidden title and venue in the submitted Markdown after ${path} recovery`, async () => {
      const old = markdown("Demo old title", "Demo old venue", "Demo retained body");
      savedText = markdown(canonicalInfo.title, canonicalInfo.venue, "Demo current saved body");
      if (path === "automatic") {
        select("demo-reset", savedText, 2);
        drafts.set(draftKey("demo-reset", 1), old);
        await editOp().start();
        editInfo();
      } else if (path === "explicit") {
        select("demo-reset", savedText, 2);
        await editOp().start();
        __editTest.handle(state("room-current", [], 2));
        const key = `${draftKey("demo-reset", 1)}:copy:shared-retained`;
        drafts.set(key, old);
        await editOp().recoverDraft(key);
      } else {
        select("demo-reset", old, 1);
        await editOp().start();
        __editTest.handle(state("room-old"));
        const info = savedInfoDraft({ ...canonicalInfo, title: "Demo old title", venue: "Demo old venue" })!;
        editStore().set({ info: { ...info }, infoBase: { ...info } });
        if (path === "conflict") {
          const fetch = globalThis.fetch;
          let first = true;
          mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
            if (String(url).endsWith("/minutes/edit") && first) {
              first = false;
              return Response.json({ ok: false, current_version: 2, current_minutes: savedText,
                current_info: canonicalInfo }, { status: 409 });
            }
            return fetch(url, init);
          });
          await editOp().backfill();
        } else if (path === "peer") {
          __editTest.handle(frame("edit.saved", { version: 2, by: "Demo peer" }));
        } else {
          __editTest.handle({ t: "closed" });
          __editTest.handle({ t: "hello" });
          __editTest.handle(state("room-old", [], 2, false));
        }
      }
      if (path !== "conflict") editOp().setInfo({ venue: "Demo local chosen venue" });
      await editOp().backfill();
      assert.equal(posted.length, 1);
      assert.equal(posted[0].base_version, 2);
      assert.equal(posted[0].minutes, markdown(canonicalInfo.title, canonicalInfo.venue, "Demo retained body"));
      assert.deepEqual(posted[0].info, path === "conflict" ? undefined : { venue: "Demo local chosen venue" });
      assert.ok(!String(posted[0].minutes).includes("Demo old title"));
      assert.ok(!String(posted[0].minutes).includes("Demo old venue"));
    });
  }

  it("keeps an in-progress body composition when a peer header read finishes", async () => {
    const old = markdown("Demo old title", "Demo old venue", "Demo retained body");
    savedText = markdown(canonicalInfo.title, canonicalInfo.venue, "Demo current saved body");
    select("demo-reset", old, 1);
    await editOp().start();
    __editTest.handle(state("room-old"));
    const textarea = { value: splitMinutesHeader(old).body + "Demo pending composition" };
    globals.document = { getElementById: () => textarea };
    setComposing(true);
    __editTest.handle(frame("edit.saved", { version: 2 }));
    await settled();
    assert.ok(editStore().get().text.startsWith(`# ${canonicalInfo.title}\n`));
    assert.ok(editStore().get().text.endsWith("Demo pending composition"));
    pagehide!();
    assert.ok(values().some((text) => text.endsWith("Demo pending composition")));
  });

  it("rejects a pending canonical header read after a reset and A-B-A navigation", async () => {
    await open();
    let complete!: (response: Response) => void;
    const response = new Promise<Response>((resolve) => { complete = resolve; });
    const fetch = globalThis.fetch;
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => String(url).includes("/minutes?")
      ? response : fetch(url, init));
    __editTest.handle(frame("edit.saved", { version: 2 }));
    select("demo-other");
    select();
    await editOp().start();
    __editTest.handle(state("room-fresh"));
    complete(Response.json({ ok: true, version: 2,
      minutes: markdown("Demo retired title", "Demo retired venue", "Demo retired body"), info: canonicalInfo }));
    await settled();
    assert.equal(editStore().get().base, 1);
    assert.equal(editStore().get().text, "Demo original minutes");
    assert.equal(posted.length, 0);
  });

  for (const finish of ["cancel", "save"]) {
    for (const replacement of ["body", "info", "both"]) {
      it(`${finish} preserves a captured metadata copy after another editor replaces ${replacement}`, async () => {
        await open();
        editInfo();
        editOp().setInfo({ venue: "Demo retained venue" });
        __editTest.handle(frame("edit.reset", { version: 2 }));
        await settled();
        __editTest.handle(state("room-current", [], 2));
        const key = editStore().get().sharedDrafts.find((draft) => drafts.has(`${draft.key}:info`))!.key;
        await editOp().recoverDraft(key);
        editOp().restoreInfo();
        const body = drafts.get(key)!;
        const info = drafts.get(`${key}:info`)!;
        let complete!: (response: Response) => void;
        let pending: Promise<void> | undefined;
        if (finish === "save") {
          const response = new Promise<Response>((resolve) => { complete = resolve; });
          const fetch = globalThis.fetch;
          mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => String(url).endsWith("/minutes/edit")
            ? response : fetch(url, init));
          pending = editOp().backfill();
        }
        const nextBody = replacement === "info" ? body : "Demo independently edited body";
        const nextInfo = replacement === "body" ? info : JSON.stringify({ venue: "Demo independently edited venue" });
        drafts.set(key, nextBody);
        drafts.set(`${key}:info`, nextInfo);
        if (finish === "cancel") editOp().cancel();
        else {
          complete(Response.json({ ok: true, version: 3, base_version: 2, hwpx: [] }));
          await pending;
        }
        assert.equal(drafts.get(key), nextBody);
        assert.equal(drafts.get(`${key}:info`), nextInfo);
        select("demo-other");
        select();
        await editOp().start();
        assert.ok(editStore().get().sharedDrafts.some((draft) => draft.key === key));
      });
    }
  }

  it("keeps the metadata pair immutable when the recovered body is edited and version slots are occupied", async () => {
    await open();
    editInfo();
    editOp().setInfo({ venue: "Demo retained venue" });
    __editTest.handle(frame("edit.reset", { version: 2 }));
    await settled();
    __editTest.handle(state("room-current", [], 2));
    const key = editStore().get().sharedDrafts.find((draft) => drafts.has(`${draft.key}:info`))!.key;
    const body = drafts.get(key)!;
    const info = drafts.get(`${key}:info`)!;
    await editOp().recoverDraft(key);
    drafts.set(draftKey("demo-reset", 1), "Demo independent older private body");
    drafts.set(draftKey("demo-reset", 2), "Demo independent current private body");
    editOp().setText("Demo reviewed changed body");
    assert.notEqual(editStore().get().recoveryKey, key);
    assert.equal(drafts.get(key), body);
    assert.equal(drafts.get(`${key}:info`), info);
    pagehide!();
    assert.equal(drafts.get(key), body);
    assert.equal(drafts.get(`${key}:info`), info);
    assert.ok(values().includes("Demo reviewed changed body"));
    assert.ok(values().includes("Demo independent older private body"));
    assert.ok(values().includes("Demo independent current private body"));
  });

  for (const finish of ["cancel", "save", "move"]) {
    it(`${finish} preserves metadata added after a private body captured its absence`, async () => {
      liveStore.set({ link: "down" });
      select();
      await editOp().start();
      editOp().setText("Demo owned private body");
      const key = editStore().get().recoveryKey!;
      const body = drafts.get(key)!;
      assert.equal(editStore().get().recoveryInfo, null);
      let complete!: (response: Response) => void;
      let pending: Promise<void> | undefined;
      if (finish === "save") {
        const response = new Promise<Response>((resolve) => { complete = resolve; });
        const fetch = globalThis.fetch;
        mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => String(url).endsWith("/minutes/edit")
          ? response : fetch(url, init));
        pending = editOp().backfill();
      }
      const info = JSON.stringify({ venue: "Demo independently added venue" });
      drafts.set(`${key}:info`, info);
      if (finish === "cancel") editOp().cancel();
      else if (finish === "move") select("demo-other");
      else {
        complete(Response.json({ ok: true, version: 2, base_version: 1, hwpx: [] }));
        await pending;
      }
      assert.equal(drafts.get(key), body);
      assert.equal(drafts.get(`${key}:info`), info);
      select("demo-other");
      select();
      await editOp().start();
      assert.ok(editStore().get().sharedDrafts.some((draft) => draft.key === key));
      assert.equal(editStore().get().recoveredInfo?.venue, "Demo independently added venue");
      assert.notEqual(editStore().get().info?.venue, "Demo independently added venue");
    });
  }

  it("does not submit a shared save until its matching canonical header read completes", async () => {
    const old = markdown("Demo old title", "Demo old venue", "Demo retained body");
    savedText = markdown(canonicalInfo.title, canonicalInfo.venue, "Demo current saved body");
    select("demo-reset", old, 1);
    await editOp().start();
    __editTest.handle(state("room-old"));
    let complete!: (response: Response) => void;
    const response = new Promise<Response>((resolve) => { complete = resolve; });
    const fetch = globalThis.fetch;
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => String(url).includes("/minutes?")
      ? (await response).clone() : fetch(url, init));
    __editTest.handle(frame("edit.saved", { version: 2 }));
    const pending = editOp().backfill();
    await settled();
    assert.equal(posted.length, 0);
    complete(Response.json({ ok: true, version: 2, minutes: savedText, info: canonicalInfo }));
    await pending;
    assert.equal(posted.length, 1);
    assert.equal(posted[0].minutes, markdown(canonicalInfo.title, canonicalInfo.venue, "Demo retained body"));
  });

  function standardMinutes(title: string, project: string, date: string, venue: string, body: string): string {
    return "# " + title + "\n-" + project + "\n\n" + date + ". Demo issuer;\n\n"
      + "Demo real summary mentioning 2026-10-20.\n\n## 회의 개요\n- 목적: Demo purpose\n"
      + "- 일시: " + date + " 14:00~15:00\n- 장소: " + venue + "\n\n## Decisions\n- " + body + "\n";
  }

  for (const path of ["automatic", "explicit", "conflict", "peer", "reconnect"]) {
    it("submits the complete winning project/date prefix after " + path + " recovery", async () => {
      const old = standardMinutes("Demo old title", "Demo old project", "2026-10-17", "Demo old venue", "Demo retained body");
      savedText = standardMinutes(canonicalInfo.title, canonicalInfo.project, canonicalInfo.meeting_date,
        canonicalInfo.venue, "Demo saved body");
      if (path === "automatic") {
        select("demo-reset", savedText, 2);
        drafts.set(draftKey("demo-reset", 1), old);
        await editOp().start();
        editInfo();
      } else if (path === "explicit") {
        select("demo-reset", savedText, 2);
        await editOp().start();
        __editTest.handle(state("room-current", [], 2));
        const key = draftKey("demo-reset", 1) + ":copy:shared-standard";
        drafts.set(key, old);
        await editOp().recoverDraft(key);
      } else {
        select("demo-reset", old);
        await editOp().start();
        __editTest.handle(state("room-old"));
        const oldInfo = savedInfoDraft({ ...canonicalInfo, title: "Demo old title", project: "Demo old project",
          meeting_date: "2026-10-17", venue: "Demo old venue" })!;
        editStore().set({ info: { ...oldInfo }, infoBase: { ...oldInfo } });
        if (path === "conflict") {
          const fetch = globalThis.fetch;
          let first = true;
          mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
            if (String(url).endsWith("/minutes/edit") && first) {
              first = false;
              return Response.json({ ok: false, current_version: 2, current_minutes: savedText,
                current_info: canonicalInfo }, { status: 409 });
            }
            return fetch(url, init);
          });
          await editOp().backfill();
        } else if (path === "peer") {
          __editTest.handle(frame("edit.saved", { version: 2 }));
        } else {
          __editTest.handle({ t: "closed" });
          __editTest.handle({ t: "hello" });
          __editTest.handle(state("room-old", [], 2, false));
        }
        await settled();
      }
      const visible = splitMinutesHeader(editStore().get().text).body;
      assert.ok(visible.includes("Demo real summary") && visible.includes("Demo retained body"));
      assert.ok(!visible.includes("Demo old project") && !visible.includes("Demo current project"));
      assert.ok(!visible.includes("Demo issuer") && !visible.includes("# Demo"));
      editOp().setInfo({ agenda: "Demo locally chosen agenda" });
      await editOp().backfill();
      assert.equal(posted.length, 1);
      assert.equal(posted[0].base_version, 2);
      assert.equal(posted[0].minutes, standardMinutes(canonicalInfo.title, canonicalInfo.project,
        canonicalInfo.meeting_date, canonicalInfo.venue, "Demo retained body"));
      assert.deepEqual(posted[0].info, { agenda: "Demo locally chosen agenda" });
    });
  }

  it("retires composition on disconnect and applies new peer relays without another composition", async () => {
    const peer = openShared([], true, "Demo original minutes").doc;
    select();
    await editOp().start();
    __editTest.handle(state("room-old", [toB64(Y.encodeStateAsUpdate(peer))], 1, false));
    const generation = editStore().get().generation;
    const textarea = { value: "Demo original minutes Demo pending composition", selectionStart: 0, selectionEnd: 0 };
    globals.document = { getElementById: () => textarea };
    drafts.set(draftKey("demo-reset", 1), "Demo independent private body");
    setComposing(true, generation);
    peer.getText("minutes").insert(0, "Demo held peer ");
    __editTest.handle(frame("edit.update", { seq: 1, u: toB64(Y.encodeStateAsUpdate(peer)) }));
    __editTest.handle({ t: "closed" });
    setComposing(false, generation);
    editOp().setText("Demo retired input", generation);
    __editTest.handle({ t: "hello" });
    __editTest.handle(state("room-old", [toB64(Y.encodeStateAsUpdate(peer))], 1, false));
    peer.getText("minutes").insert(0, "Demo fresh peer ");
    __editTest.handle(frame("edit.update", { seq: 2, u: toB64(Y.encodeStateAsUpdate(peer)) }));
    for (const callback of callbacks.splice(0)) callback();
    const text = editStore().get().text;
    assert.ok(text.includes("Demo fresh peer") && text.includes("Demo held peer"));
    assert.ok(text.includes("Demo pending composition") && !text.includes("Demo retired input"));
    assert.equal(drafts.get(draftKey("demo-reset", 1)), "Demo independent private body");
    assert.ok(values().some((value) => value.includes("Demo pending composition")));
    assert.ok(values().some((value) => value.includes("Demo held peer")));
    peer.destroy();
  });

  for (const finish of ["retry", "cancel", "recover"]) {
    it("keeps a failed reset read fenced and allows " + finish, async () => {
      await open();
      editOp().setText("Demo retained before read failure");
      const fetch = globalThis.fetch;
      let fail = true;
      mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
        if (String(url).includes("/minutes?") && fail) throw new TypeError("Synthetic current read unavailable");
        return fetch(url, init);
      });
      __editTest.handle(frame("edit.reset", { version: 2 }));
      await settled();
      const failed = editStore().get();
      assert.equal(failed.busy, false);
      assert.equal(failed.resetPending, true);
      assert.equal(__editTest.text(), null);
      editOp().setText("Demo forbidden retired edit", failed.generation);
      await editOp().backfill();
      assert.equal(posted.length, 0);
      assert.notEqual(editStore().get().text, "Demo forbidden retired edit");
      if (finish === "cancel") {
        editOp().cancel();
        assert.equal(editStore().get().open, false);
      } else {
        fail = false;
        if (finish === "recover") {
          await editOp().recoverDraft(failed.sharedDrafts[0].key);
          assert.equal(editStore().get().shared, false);
          assert.equal(editStore().get().resetPending, false);
          assert.equal(editStore().get().text, "Demo retained before read failure");
        } else {
          await editOp().retryReset(failed.generation);
          const join = __editTest.admission().join;
          assert.ok(join);
          __editTest.handle(state("room-fresh", [], 2));
          assert.equal(editStore().get().resetPending, false);
          assert.equal(editStore().get().busy, false);
          assert.equal(editStore().get().text, savedText);
          assert.equal(editStore().get().base, 2);
          await editOp().retryReset(failed.generation);
          assert.equal(__editTest.admission().join, join, "retired retry callbacks cannot replace the current admission");
        }
      }
      assert.ok(values().includes("Demo retained before read failure"));
    });
  }

  it("a canceled reset read cannot reopen or seed the retired editor", async () => {
    await open();
    let complete!: (response: Response) => void;
    const pending = new Promise<Response>((resolve) => { complete = resolve; });
    const fetch = globalThis.fetch;
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => String(url).includes("/minutes?")
      ? pending : fetch(url, init));
    __editTest.handle(frame("edit.reset", { version: 2 }));
    assert.equal(editStore().get().resetPending, true);
    editOp().cancel();
    complete(Response.json({ ok: true, minutes: savedText, version: 2, info: canonicalInfo }));
    await settled();
    assert.equal(editStore().get().open, false);
    assert.equal(__editTest.text(), null);
    assert.equal(__editTest.admission().join, null);
  });

  for (const failure of ["body", "info"]) {
    for (const boundary of ["reset", "closed", "cancel", "navigation", "pagehide", "private-navigation"]) {
      it("keeps live body/info recovery through " + boundary + " when " + failure + " retention fails", async () => {
        if (boundary === "private-navigation") {
          liveStore.set({ link: "down" });
          select();
          await editOp().start();
        } else await open();
        editInfo();
        editOp().setInfo({ venue: "Demo unsaved quota venue" });
        editOp().setText("Demo local quota body");
        const independent = draftKey("demo-reset", 1);
        drafts.set(independent, "Demo independent private quota body");
        mock.method(globalThis.localStorage, "setItem", (key: string, text: string) => {
          if (failure === "body" || key.endsWith(":info")) throw new Error("Synthetic storage quota");
          drafts.set(key, text);
        });
        if (boundary === "reset") {
          __editTest.handle(frame("edit.reset", { version: 2 }));
          await settled();
          __editTest.handle(state("room-fresh", [], 2));
        } else if (boundary === "closed") {
          __editTest.handle({ t: "closed" });
          __editTest.handle({ t: "hello" });
          __editTest.handle(state("room-old", [], 1));
        } else if (boundary === "cancel") {
          editOp().cancel();
          await editOp().start();
        } else if (boundary === "pagehide") pagehide!();
        else {
          select("demo-other");
          select();
          await editOp().start();
        }
        const copies = editStore().get().sharedDrafts.filter((copy) => copy.temporary);
        assert.ok(copies.length > 0, "the failed retention is visibly a tab-local recovery choice");
        assert.equal(drafts.get(independent), "Demo independent private quota body");
        let recovered = false;
        for (const copy of copies) {
          await editOp().recoverDraft(copy.key);
          if (editStore().get().recoveredInfo?.venue !== "Demo unsaved quota venue") continue;
          recovered = true;
          assert.equal(editStore().get().info?.venue, canonicalInfo.venue);
          assert.ok(editStore().get().text.includes("Demo local quota body"));
          assert.equal(posted.length, 0, "reviewing a volatile copy neither saves nor applies its info");
          editOp().restoreInfo();
          await editOp().backfill();
          assert.deepEqual(posted[0].info, { venue: "Demo unsaved quota venue" });
          assert.ok(String(posted[0].minutes).includes("Demo local quota body"));
          break;
        }
        assert.equal(recovered, true);
        assert.equal(drafts.get(independent), "Demo independent private quota body");
      });
    }
  }
});
