// Exercise the real editor operations with deferred HTTP responses and synthetic meetings.
import assert from "node:assert/strict";
import { after, afterEach, beforeEach, describe, it, mock } from "node:test";
import { liveStore, startLive } from "../../lib/live.ts";
import { reg } from "../../registry.ts";
import { pastStore } from "../past/past-store.ts";
import { draftKey } from "./backfill.ts";
import { parseDraftKey } from "./backfill.ts";
import { __editTest, editOp, editStore } from "./edit-store.ts";
import { wsOp, wsStore } from "./workspace-store.ts";
import { config } from "../../lib/config.ts";
import { forgetRecordingAccount } from "../../lib/offline-shell.ts";
import { keepLines, migrateAndReadKeptLines } from "../note/memo-kept.ts";
import { EMPTY_LOCAL_INFO, readLocalNote, writeLocalNote } from "../note/local-note.ts";
import * as Y from "yjs";
import { applyLocalText, openShared, toB64 } from "./coedit-core.ts";
import { answerConfirms } from "../../lib/confirm-fake.ts";
import { closeUnansweredConfirm } from "../../lib/notice-fakes.ts";
import { confirmPending } from "../../lib/confirm.ts";

const globals = globalThis as unknown as Record<string, unknown>;
const savedGlobals = new Map<string, PropertyDescriptor | undefined>(["window", "document", "localStorage", "WebSocket", "location"].map(
  (key) => [key, Object.getOwnPropertyDescriptor(globalThis, key)],
));
const workspaceInitial = structuredClone(wsStore().get());
const liveInitial = structuredClone(liveStore.get());
const pastInitial = structuredClone(pastStore.get());
let frames: FrameRequestCallback[] = [];

class Socket {
  static OPEN = 1;
  static CONNECTING = 0;
  readyState = 1;
  send(_message: string): void {}
}

function select(sid: string, original = "Original minutes", version = 1): void {
  wsStore().set({ sid, currentVersion: version, currentMinutesRaw: original, view: "doc" });
}

let stopAnswering: () => void;

async function cancelEdit(): Promise<void> {
  editOp().cancel();
  const tick = () => new Promise((resolve) => setTimeout(resolve, 0));
  await tick();
  while (confirmPending()) await tick();
}

function deferred() {
  let resolve!: (response: Response) => void;
  const promise = new Promise<Response>((done) => { resolve = done; });
  return { promise, resolve };
}

function success(url: string): Response {
  if (url.includes("/minutes/html")) return Response.json({ ok: true, html: "<p>Saved</p>", version: 3 });
  if (url.includes("/minutes?")) return Response.json({ ok: true, minutes: "Newest minutes", version: 3 });
  if (url.includes("/session?")) return Response.json({ ok: true, session: { review_stage: "review_pending" } });
  return Response.json({ ok: true, html: "<p>Preview</p>", errors: [], renders: [] });
}

describe("editor recovery and request ownership", () => {
  beforeEach(() => {
    frames = [];
    globals.window = {
      setTimeout: () => 1, clearTimeout: () => {}, addEventListener: () => {},
      requestAnimationFrame: (callback: FrameRequestCallback) => { frames.push(callback); return 1; },
    };
    stopAnswering = answerConfirms(() => true);
    globals.document = { getElementById: () => null, addEventListener: () => {} };
    const drafts = new Map<string, string>();
    globals.localStorage = {
      get length() { return drafts.size; },
      key: (index: number) => [...drafts.keys()][index] ?? null,
      getItem: (key: string) => drafts.get(key) ?? null,
      setItem: (key: string, value: string) => { drafts.set(key, value); },
      removeItem: (key: string) => { drafts.delete(key); },
    };
    globals.WebSocket = Socket;
    globals.location = { protocol: "http:", host: "localhost" };
    startLive();
    __editTest.reset();
    wsStore().set(structuredClone(workspaceInitial));
    liveStore.set({ ...structuredClone(liveInitial), link: "connecting" });
    editOp();
    mock.method(globalThis, "fetch", async (url: string) => success(String(url)));
  });
  afterEach(() => {
    stopAnswering();
    closeUnansweredConfirm();
    __editTest.reset();
    wsStore().set(structuredClone(workspaceInitial));
    liveStore.set(structuredClone(liveInitial));
    pastStore.set(structuredClone(pastInitial));
    mock.restoreAll();
  });
  after(() => {
    for (const [key, descriptor] of savedGlobals) {
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else delete globals[key];
    }
  });

  it("restores an older draft with a live socket, compares the new base, and consumes it on save", async () => {
    liveStore.set({ link: "up" });
    localStorage.setItem(draftKey("demo-a", 1), "My kept draft");
    select("demo-a", "Newest minutes", 2);
    await editOp().start();
    assert.equal(editStore().get().shared, false);
    assert.equal(editStore().get().text, "My kept draft");
    assert.equal(editStore().get().original, "Newest minutes");
    assert.equal(editStore().get().rebasedFrom, 1);
    assert.equal(localStorage.getItem(draftKey("demo-a", 1)), null);
    assert.equal(localStorage.getItem(draftKey("demo-a", 2)), "My kept draft");
    let posted: Record<string, unknown> | null = null;
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      if (String(url).endsWith("/minutes/edit")) {
        posted = JSON.parse(String(init?.body));
        return Response.json({ ok: true, version: 3, base_version: 2, hwpx: [] });
      }
      return success(String(url));
    });
    await editOp().backfill();
    assert.equal((posted as Record<string, unknown> | null)?.base_version, 2);
    assert.equal((posted as Record<string, unknown> | null)?.minutes, "My kept draft");
    assert.equal(localStorage.getItem(draftKey("demo-a", 2)), null);
    assert.equal(editStore().get().noteFor, "demo-a");
    __editTest.reset();
    await editOp().start();
    assert.notEqual(editStore().get().text, "My kept draft");
  });

  it("keeps an account's memo and drafts through a sign-out and shows them to that account only", async () => {
    const before = { ...config };
    config.features = [...config.features, "accounts"];
    const signIn = (email: string) => { config.userEmail = email; };
    const openDraft = async () => {
      __editTest.reset();
      select("demo-a");
      await editOp().start();
      return editStore().get().text;
    };
    const seen = async () => ({
      memo: migrateAndReadKeptLines("demo-a").map((line) => line.text),
      note: readLocalNote()?.info.title ?? "",
      draft: await openDraft(),
    });
    const own = { memo: ["Alice memo"], note: "Alice title", draft: "Alice draft" };
    const none = { memo: [], note: "", draft: "Original minutes" };
    try {
      signIn("alice@example.com");
      assert.equal(keepLines("demo-a", [{ id: "m1", text: "Alice memo" }]), true);
      assert.equal(writeLocalNote({ info: { ...EMPTY_LOCAL_INFO, title: "Alice title" }, blocks: [], sent: null }), true);
      localStorage.setItem(draftKey("demo-a", 1, "alice@example.com"), "Alice draft");

      await forgetRecordingAccount();
      signIn("bob@example.com");
      assert.deepEqual(await seen(), none);
      await cancelEdit();

      await forgetRecordingAccount();
      signIn("alice@example.com");
      assert.deepEqual(await seen(), own);
    } finally {
      Object.assign(config, before);
    }
  });

  it("keeps the old durable draft if writing its new key fails", async () => {
    localStorage.setItem(draftKey("demo-a", 1), "My kept draft");
    mock.method(localStorage, "setItem", () => { throw new Error("synthetic quota"); });
    select("demo-a", "Newest minutes", 2);
    await editOp().start();
    assert.equal(editStore().get().text, "My kept draft");
    assert.equal(localStorage.getItem(draftKey("demo-a", 1)), "My kept draft");
  });

  for (const finish of ["save", "cancel"]) {
    for (const quotaPersists of [false, true]) {
      it(`${finish} consumes the fallback draft when migration fails and quota persists=${quotaPersists}`, async () => {
        localStorage.setItem(draftKey("demo-a", 1), "Original kept draft");
        const setItem = localStorage.setItem;
        let writes = 0;
        mock.method(localStorage, "setItem", (key: string, value: string) => {
          if (++writes === 1 || quotaPersists) throw new Error("synthetic quota");
          setItem(key, value);
        });
        select("demo-a", "Newest minutes", 2);
        await editOp().start();
        assert.equal(editStore().get().recoveryBase, 1);
        assert.equal(editStore().get().text, "Original kept draft");
        editOp().setText("Corrected recovered draft");
        assert.equal(localStorage.getItem(draftKey("demo-a", 1)),
          quotaPersists ? "Original kept draft" : "Corrected recovered draft");
        assert.equal(localStorage.getItem(draftKey("demo-a", 2)), null);
        if (finish === "save") {
          mock.method(globalThis, "fetch", async (url: string) => {
            if (String(url).endsWith("/minutes/edit")) return Response.json({ ok: true, version: 3, base_version: 2 });
            if (String(url).includes("/minutes?")) return Response.json({ ok: true, version: 3, minutes: "Corrected recovered draft" });
            return success(String(url));
          });
          await editOp().backfill();
        } else await cancelEdit();
        assert.equal(localStorage.length, 0);
        await editOp().start();
        assert.equal(editStore().get().text, finish === "save" ? "Corrected recovered draft" : "Newest minutes");
        assert.equal(editStore().get().rebasedFrom, null);
      });
    }

    it(`${finish} preserves an independently replaced fallback draft`, async () => {
      localStorage.setItem(draftKey("demo-a", 1), "Kept draft");
      const setItem = localStorage.setItem;
      mock.method(localStorage, "setItem", () => { throw new Error("synthetic quota"); });
      select("demo-a", "Newest minutes", 2);
      await editOp().start();
      editOp().setText("Corrected recovered draft");
      const gate = deferred();
      mock.method(globalThis, "fetch", async (url: string) => String(url).endsWith("/minutes/edit")
        ? gate.promise : success(String(url)));
      const pending = finish === "save" ? editOp().backfill() : null;
      setItem(draftKey("demo-a", 1), "New independent draft");
      if (pending) {
        gate.resolve(Response.json({ ok: true, version: 3, base_version: 2 }));
        await pending;
      } else await cancelEdit();
      assert.equal(localStorage.getItem(draftKey("demo-a", 1)), "New independent draft");
    });
  }

  for (const bases of [[1], [2], [1, 2]]) {
    it(`consumes already committed drafts v${bases.join(",")} before a later edit can resurrect them`, async () => {
      for (const base of bases) localStorage.setItem(draftKey("demo-a", base), "Already committed minutes");
      select("demo-a", "Already committed minutes", 2);
      await editOp().start();
      assert.equal(localStorage.length, 0);
      editOp().setText("Later corrected minutes");
      mock.method(globalThis, "fetch", async (url: string) => {
        if (String(url).endsWith("/minutes/edit")) return Response.json({ ok: true, version: 3, base_version: 2 });
        if (String(url).includes("/minutes?")) return Response.json({ ok: true, version: 3, minutes: "Later corrected minutes" });
        return success(String(url));
      });
      await editOp().backfill();
      await editOp().start();
      assert.equal(editStore().get().text, "Later corrected minutes");
      assert.equal(editStore().get().rebasedFrom, null);
      assert.equal(localStorage.length, 0);
    });
  }

  it("a 409 retains the draft and newest original across reopen, then saves against the new base", async () => {
    select("demo-a");
    await editOp().start();
    editOp().setText("My edited minutes");
    const bases: unknown[] = [];
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      if (String(url).endsWith("/minutes/edit")) {
        bases.push(JSON.parse(String(init?.body)).base_version);
        if (bases.length === 1) return Response.json({
          ok: false, error: "New version", current_version: 2, current_minutes: "Newest minutes",
        }, { status: 409 });
        return Response.json({ ok: true, version: 3, base_version: 2, hwpx: [] });
      }
      return success(String(url));
    });
    // The document refresh is separate from the retained editor state.
    mock.method(wsOp(), "refreshDoc", async () => {});
    await editOp().backfill();
    assert.equal(editStore().get().base, 2);
    assert.equal(editStore().get().text, "My edited minutes");
    assert.equal(editStore().get().original, "Newest minutes");
    assert.equal(editStore().get().rebasedFrom, 1);
    assert.equal(localStorage.getItem(draftKey("demo-a", 1)), null);
    assert.equal(localStorage.getItem(draftKey("demo-a", 2)), "My edited minutes");
    __editTest.reset();
    select("demo-a", "Newest minutes", 2);
    await editOp().start();
    assert.equal(editStore().get().text, "My edited minutes");
    assert.equal(editStore().get().original, "Newest minutes");
    await editOp().backfill();
    assert.deepEqual(bases, [1, 2]);
    assert.equal(localStorage.length, 0);
  });

  describe("origins sent with a save", () => {
    const text = "Draft written on v1";
    let posted: { base_version: number; origin_versions: number[]; minutes: string }[];
    let conflicts: number;

    beforeEach(() => {
      posted = [];
      conflicts = 0;
      mock.method(wsOp(), "refreshDoc", async () => {});
      mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
        const target = String(url);
        const version = wsStore().get().currentVersion;
        if (target.endsWith("/minutes/edit")) {
          posted.push(JSON.parse(String(init?.body)));
          if (conflicts-- > 0) return Response.json({
            ok: false, current_version: posted.length + 1, current_minutes: `Minutes v${posted.length + 1}`,
          }, { status: 409 });
          return Response.json({ ok: true, version: 9, base_version: posted.at(-1)?.base_version });
        }
        if (target.includes("/minutes?")) return Response.json({ ok: true, minutes: `Minutes v${version}`, version });
        return success(target);
      });
    });

    const reopen = async (version: number) => {
      __editTest.reset();
      select("demo-a", `Minutes v${version}`, version);
      await editOp().start();
    };
    const conflict = async (times = 1) => {
      select("demo-a", "Minutes v1", 1);
      await editOp().start();
      editOp().setText(text);
      conflicts = times;
      for (let i = 0; i < times; i++) await editOp().backfill();
    };
    const sent = () => posted.at(-1);

    it("names no other version for an ordinary edit", async () => {
      select("demo-a", "Minutes v1", 1);
      await editOp().start();
      editOp().setText(text);
      assert.equal(localStorage.length, 1);
      await editOp().backfill();
      assert.deepEqual([sent()?.base_version, sent()?.origin_versions], [1, []]);
    });

    it("names the first version after a conflict", async () => {
      await conflict();
      await editOp().backfill();
      assert.deepEqual([sent()?.base_version, sent()?.origin_versions, sent()?.minutes], [2, [1], text]);
      assert.equal(localStorage.length, 0);
    });

    it("names every version it passed through, after closing and reopening each time", async () => {
      await conflict(2);
      await reopen(3);
      assert.equal(editStore().get().text, text);
      editOp().setText(`${text} again`);
      await reopen(4);
      await editOp().backfill();
      assert.deepEqual([sent()?.base_version, sent()?.origin_versions], [4, [1, 2, 3]]);
      assert.equal(localStorage.length, 0);
    });

    it("names the version of an older draft restored at start", async () => {
      localStorage.setItem(draftKey("demo-a", 1), text);
      await reopen(2);
      await reopen(2);
      await editOp().backfill();
      assert.deepEqual([sent()?.base_version, sent()?.origin_versions], [2, [1]]);
    });

    it("names the version of a set-aside copy chosen from the list", async () => {
      const key = `${draftKey("demo-a", 1)}:copy:shared-one`;
      localStorage.setItem(key, text);
      select("demo-a", "Minutes v2", 2);
      await editOp().start();
      await editOp().recoverDraft(key);
      await reopen(2);
      assert.equal(editStore().get().text, text);
      await editOp().backfill();
      assert.deepEqual([sent()?.base_version, sent()?.origin_versions], [2, [1]]);
    });

    it("keeps the origins of a copy set aside after a conflict in a shared edit", async () => {
      liveStore.set({ link: "up" });
      select("demo-a", "Minutes v1", 1);
      await editOp().start();
      __editTest.handle({ t: "edit.state", sid: "demo-a", base: 1, updates: [], seed: true });
      editOp().setText(text);
      conflicts = 1;
      await editOp().backfill();
      wsStore().set({ sid: null });
      liveStore.set({ link: "connecting" });
      await reopen(2);
      const copies = editStore().get().sharedDrafts.map((draft) => draft.key);
      for (const key of copies) await editOp().recoverDraft(key);
      assert.equal(editStore().get().text, text);
      await editOp().backfill();
      assert.deepEqual([sent()?.base_version, sent()?.origin_versions], [2, [1]]);
    });

    for (const already of [false, true]) {
      it(`keeps the origin of a shared draft set aside after someone else saved, with the same text already kept=${already}`, async () => {
        if (already) localStorage.setItem(`${draftKey("demo-a", 2)}:copy:shared-same`, text);
        liveStore.set({ link: "up" });
        select("demo-a", "Minutes v1", 1);
        await editOp().start();
        __editTest.handle({ t: "edit.state", sid: "demo-a", base: 1, updates: [], seed: true });
        editOp().setText(text);
        __editTest.handle({ t: "edit.saved", sid: "demo-a", version: 2 });
        wsStore().set({ sid: null });
        liveStore.set({ link: "connecting" });
        await reopen(2);
        const copies = editStore().get().sharedDrafts;
        assert.equal(copies.length, 1);
        await editOp().recoverDraft(copies[0].key);
        assert.equal(editStore().get().text, text);
        await editOp().backfill();
        assert.deepEqual([sent()?.base_version, sent()?.origin_versions], [2, [1]]);
      });
    }

    it("keeps the older draft where it is when its origin cannot be stored", async () => {
      localStorage.setItem(draftKey("demo-a", 1), text);
      const setItem = localStorage.setItem;
      mock.method(localStorage, "setItem", (key: string, value: string) => {
        if (key.endsWith(":from")) throw new Error("synthetic quota");
        setItem(key, value);
      });
      await reopen(2);
      assert.equal(localStorage.getItem(draftKey("demo-a", 1)), text);
      assert.equal(localStorage.getItem(draftKey("demo-a", 2)), null);
      await reopen(2);
      await editOp().backfill();
      assert.deepEqual(sent()?.origin_versions, [1]);
    });

    it("counts an unreadable origin record as unknown", async () => {
      localStorage.setItem(draftKey("demo-a", 2), text);
      localStorage.setItem(`${draftKey("demo-a", 2)}:from`, "{broken");
      await reopen(2);
      await editOp().backfill();
      assert.equal(sent()?.origin_versions, null);
    });
  });

  for (const shared of [false, true]) {
    it(`preserves an occupied v2 draft through a v1 conflict, correction, save and reopen with shared=${shared}`, async () => {
      select("demo-a");
      if (shared) liveStore.set({ link: "up" });
      await editOp().start();
      if (shared) __editTest.handle({ t: "edit.state", sid: "demo-a", base: 1, updates: [], seed: true });
      editOp().setText("First tab draft");
      // A second tab edited v2 privately, then closed without discarding its browser copy.
      localStorage.setItem(draftKey("demo-a", 2), "Second tab draft");
      let version = 2;
      let minutes = "Newest minutes";
      const posted: { base_version: number; minutes: string; shared_edit: boolean }[] = [];
      mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
        const target = String(url);
        if (target.endsWith("/minutes/edit")) {
          const body = JSON.parse(String(init?.body));
          posted.push(body);
          if (posted.length === 1) return Response.json({
            ok: false, current_version: version, current_minutes: minutes,
          }, { status: 409 });
          version = 3;
          minutes = body.minutes;
          return Response.json({ ok: true, version, base_version: 2 });
        }
        if (target.includes("/minutes/html?")) return Response.json({ ok: true, version, html: "<p>Minutes</p>" });
        if (target.includes("/minutes?")) return Response.json({ ok: true, version, minutes });
        return success(target);
      });
      await editOp().backfill();
      await wsOp().refreshDoc("current", "main");
      assert.equal(editStore().get().base, 2);
      assert.equal(editStore().get().original, "Newest minutes");
      assert.equal(editStore().get().recoveryBase, 1);
      assert.equal(localStorage.getItem(draftKey("demo-a", 1)), "First tab draft");
      assert.equal(localStorage.getItem(draftKey("demo-a", 2)), "Second tab draft");
      editOp().setText("First tab corrected draft");
      assert.equal(localStorage.getItem(draftKey("demo-a", 1)), "First tab corrected draft");
      assert.equal(localStorage.getItem(draftKey("demo-a", 2)), "Second tab draft");
      await editOp().backfill();
      assert.deepEqual(posted.map((body) => body.base_version), [1, 2]);
      assert.deepEqual(posted.map((body) => body.shared_edit), [shared, shared]);
      assert.equal(posted[1].minutes, "First tab corrected draft");
      assert.equal(localStorage.getItem(draftKey("demo-a", 1)), null);
      assert.equal(localStorage.getItem(draftKey("demo-a", 2)), "Second tab draft");
      assert.equal(wsStore().get().currentMinutesRaw, "First tab corrected draft");
      await editOp().start();
      assert.equal(editStore().get().shared, false);
      assert.equal(editStore().get().text, "Second tab draft");
      assert.equal(editStore().get().original, "First tab corrected draft");
      assert.equal(editStore().get().rebasedFrom, 2);
      await cancelEdit();
      await editOp().start();
      if (shared) __editTest.handle({ t: "edit.state", sid: "demo-a", base: 3, updates: [], seed: true });
      assert.equal(editStore().get().text, "First tab corrected draft");
      assert.equal(localStorage.length, 0);
    });
  }

  it("keeps the owned older key when a startup migration destination becomes occupied", async () => {
    const oldKey = draftKey("demo-a", 1);
    const newKey = draftKey("demo-a", 2);
    localStorage.setItem(oldKey, "First tab draft");
    const getItem = localStorage.getItem;
    let choosingOlder = false;
    mock.method(localStorage, "getItem", (key: string) => {
      const value = getItem(key);
      if (key === newKey && value === null) choosingOlder = true;
      if (key === oldKey && choosingOlder) {
        // The destination changes after start selected the old copy, before it moves it.
        localStorage.setItem(newKey, "Second tab draft");
        choosingOlder = false;
      }
      return value;
    });
    select("demo-a", "Newest minutes", 2);
    await editOp().start();
    assert.equal(editStore().get().text, "First tab draft");
    assert.equal(editStore().get().recoveryBase, 1);
    assert.equal(localStorage.getItem(oldKey), "First tab draft");
    assert.equal(localStorage.getItem(newKey), "Second tab draft");
    editOp().setText("First tab corrected draft");
    assert.equal(localStorage.getItem(oldKey), "First tab corrected draft");
    assert.equal(localStorage.getItem(newKey), "Second tab draft");
    await cancelEdit();
    assert.equal(localStorage.getItem(oldKey), null);
    assert.equal(localStorage.getItem(newKey), "Second tab draft");
    await editOp().start();
    assert.equal(editStore().get().text, "Second tab draft");
  });

  it("retains a separate owned copy when both version slots are occupied through another conflict and save", async () => {
    select("demo-a");
    liveStore.set({ link: "up" });
    await editOp().start();
    __editTest.handle({ t: "edit.state", sid: "demo-a", base: 1, updates: [], seed: true });
    editOp().setText("Shared recovery draft");
    localStorage.setItem(draftKey("demo-a", 1), "Independent older draft");
    localStorage.setItem(draftKey("demo-a", 2), "Independent newer draft");
    let version = 2;
    let minutes = "Newest minutes";
    const bases: number[] = [];
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const target = String(url);
      if (target.endsWith("/minutes/edit")) {
        const body = JSON.parse(String(init?.body));
        bases.push(body.base_version);
        if (bases.length <= 2) return Response.json({
          ok: false, current_version: version, current_minutes: minutes,
        }, { status: 409 });
        version = 4;
        minutes = body.minutes;
        return Response.json({ ok: true, version, base_version: 3 });
      }
      if (target.includes("/minutes/html?")) return Response.json({ ok: true, version, html: "<p>Minutes</p>" });
      if (target.includes("/minutes?")) return Response.json({ ok: true, version, minutes });
      return success(target);
    });
    await editOp().backfill();
    const copyKey = editStore().get().recoveryKey!;
    assert.notEqual(copyKey, draftKey("demo-a", 1));
    assert.notEqual(copyKey, draftKey("demo-a", 2));
    assert.deepEqual(parseDraftKey(copyKey), { sid: "demo-a", base: 1 });
    assert.equal(localStorage.getItem(copyKey), "Shared recovery draft");
    editOp().setText("Corrected shared recovery draft");
    version = 3;
    minutes = "Another new original";
    localStorage.setItem(draftKey("demo-a", 3), "Independent latest draft");
    await editOp().backfill();
    await wsOp().refreshDoc("current", "main");
    assert.equal(editStore().get().base, 3);
    assert.equal(editStore().get().recoveryKey, copyKey);
    assert.equal(localStorage.getItem(copyKey), "Corrected shared recovery draft");
    await editOp().backfill();
    assert.deepEqual(bases, [1, 2, 3]);
    assert.equal(localStorage.getItem(copyKey), null);
    assert.equal(localStorage.getItem(draftKey("demo-a", 1)), "Independent older draft");
    assert.equal(localStorage.getItem(draftKey("demo-a", 2)), "Independent newer draft");
    assert.equal(localStorage.getItem(draftKey("demo-a", 3)), "Independent latest draft");
    await editOp().start();
    assert.equal(editStore().get().text, "Independent latest draft");
    assert.equal(editStore().get().original, "Corrected shared recovery draft");
  });

  it("restores a separate current-base recovery copy and consumes it on explicit discard", async () => {
    const copyKey = `${draftKey("demo-a", 2)}:copy:demo-copy`;
    localStorage.setItem(copyKey, "Recovered separate draft");
    select("demo-a", "Newest minutes", 2);
    liveStore.set({ link: "up" });
    await editOp().start();
    assert.equal(editStore().get().shared, false);
    assert.equal(editStore().get().text, "Recovered separate draft");
    assert.equal(localStorage.getItem(copyKey), null);
    assert.equal(localStorage.getItem(draftKey("demo-a", 2)), "Recovered separate draft");
    await cancelEdit();
    assert.equal(localStorage.length, 0);
    await editOp().start();
    __editTest.handle({ t: "edit.state", sid: "demo-a", base: 2, updates: [], seed: true });
    assert.equal(editStore().get().text, "Newest minutes");
  });

  it("cleans an already committed separate copy without deleting another draft at the same base", async () => {
    const copyKey = `${draftKey("demo-a", 2)}:copy:demo-copy`;
    localStorage.setItem(copyKey, "Newest minutes");
    localStorage.setItem(draftKey("demo-a", 2), "Independent draft");
    select("demo-a", "Newest minutes", 2);
    await editOp().start();
    assert.equal(localStorage.getItem(copyKey), null);
    assert.equal(localStorage.getItem(draftKey("demo-a", 2)), "Independent draft");
    assert.equal(editStore().get().text, "Independent draft");
  });

  it("a late original fetch cannot reopen A after B is selected", async () => {
    const gate = deferred();
    select("demo-a", "");
    mock.method(globalThis, "fetch", async (url: string) =>
      String(url).includes("session_id=demo-a") ? gate.promise : success(String(url)));
    const pending = editOp().start();
    select("demo-b", "B minutes");
    await editOp().start();
    gate.resolve(Response.json({ ok: true, minutes: "A minutes" }));
    await pending;
    assert.equal(editStore().get().sid, "demo-b");
    assert.equal(editStore().get().text, "B minutes");
  });

  it("saving a rebased shared editor consumes its conflict recovery draft", async () => {
    select("demo-a");
    liveStore.set({ link: "up" });
    await editOp().start();
    __editTest.handle({ t: "edit.state", sid: "demo-a", base: 1, updates: [], seed: true });
    editOp().setText("Shared edited minutes");
    mock.method(wsOp(), "refreshDoc", async () => {});
    let saves = 0;
    mock.method(globalThis, "fetch", async () => ++saves === 1
      ? Response.json({ ok: false, current_version: 2, current_minutes: "Newest minutes" }, { status: 409 })
      : Response.json({ ok: true, version: 3, base_version: 2 }));
    await editOp().backfill();
    assert.equal(localStorage.getItem(draftKey("demo-a", 2)), "Shared edited minutes");
    await editOp().backfill();
    assert.equal(localStorage.getItem(draftKey("demo-a", 2)), null);
    assert.equal(__editTest.sid(), null);
    assert.equal(editStore().get().noteFor, "demo-a");
  });

  it("marks a reopened conflict draft as a private save before the next shared join", async () => {
    const updates: string[] = [];
    mock.method(Socket.prototype, "send", (raw: string) => {
      const message = JSON.parse(raw) as { t?: string; u?: string };
      if (message.t === "edit.update" && message.u) updates.push(message.u);
    });
    select("demo-a");
    liveStore.set({ link: "up" });
    await editOp().start();
    __editTest.handle({ t: "edit.state", sid: "demo-a", base: 1, updates: [], seed: true });
    editOp().setText("Shared conflict draft");
    let version = 2;
    let minutes = "Newest minutes";
    const posted: { shared_edit: boolean; minutes: string }[] = [];
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const target = String(url);
      if (target.endsWith("/minutes/edit")) {
        const body = JSON.parse(String(init?.body));
        posted.push(body);
        if (posted.length === 1) return Response.json({ ok: false, current_version: version, current_minutes: minutes }, { status: 409 });
        version = 3;
        minutes = body.minutes;
        return Response.json({ ok: true, version, base_version: 2 });
      }
      if (target.includes("/minutes/html?")) return Response.json({ ok: true, version, html: "<p>Minutes</p>" });
      if (target.includes("/minutes?")) return Response.json({ ok: true, version, minutes });
      return success(target);
    });
    await editOp().backfill();
    await wsOp().refreshDoc("current", "main");
    await cancelEdit();
    await editOp().start();
    assert.equal(editStore().get().shared, false);
    assert.equal(editStore().get().text, "Shared conflict draft");
    editOp().setText("Corrected after reopen");
    // The real Yjs producer's old wire still contains the pre-recovery text.
    const oldRoom = openShared(updates, false, "").doc;
    assert.equal(oldRoom.getText("minutes").toString(), "Shared conflict draft");
    oldRoom.destroy();
    await editOp().backfill();
    assert.deepEqual(posted.map((body) => body.shared_edit), [true, false]);
    assert.equal(wsStore().get().currentMinutesRaw, "Corrected after reopen");
    assert.equal(localStorage.length, 0);
    await editOp().start();
    // The real HTTP/Hub regression checks that this empty room is reseeded after a private save.
    __editTest.handle({ t: "edit.state", sid: "demo-a", base: 3, updates: [], seed: true });
    assert.equal(editStore().get().shared, true);
    assert.equal(editStore().get().text, "Corrected after reopen");
    assert.equal(editStore().get().original, "Corrected after reopen");
  });

  for (const input of ["local", "remote"]) {
    it(`keeps ${input} shared corrections after conflict through save and reopen`, async () => {
      const updates: string[] = [];
      mock.method(Socket.prototype, "send", (raw: string) => {
        const message = JSON.parse(raw) as { t?: string; u?: string };
        if (message.t === "edit.update" && message.u) updates.push(message.u);
      });
      select("demo-a");
      liveStore.set({ link: "up" });
      await editOp().start();
      __editTest.handle({ t: "edit.state", sid: "demo-a", base: 1, updates: [], seed: true });
      editOp().setText("Shared draft before comparison");
      let version = 2;
      let minutes = "Newest minutes";
      const posted: { base_version: number; minutes: string }[] = [];
      mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
        const target = String(url);
        if (target.endsWith("/minutes/edit")) {
          posted.push(JSON.parse(String(init?.body)));
          if (posted.length === 1) return Response.json({
            ok: false, current_version: version, current_minutes: minutes,
          }, { status: 409 });
          version = 3;
          minutes = posted.at(-1)!.minutes;
          // The real server broadcasts edit.saved before returning the HTTP response.
          __editTest.handle({ t: "edit.saved", sid: "demo-a", version });
          return Response.json({ ok: true, version, base_version: 2, hwpx: [] });
        }
        if (target.includes("/minutes/html?")) return Response.json({ ok: true, version, html: "<p>Minutes</p>" });
        if (target.includes("/minutes?")) return Response.json({ ok: true, version, minutes });
        return success(target);
      });
      await editOp().backfill();
      await wsOp().refreshDoc("current", "main");
      assert.equal(editStore().get().shared, true);
      assert.equal(editStore().get().base, 2);
      assert.equal(editStore().get().original, "Newest minutes");
      assert.equal(localStorage.getItem(draftKey("demo-a", 2)), "Shared draft before comparison");
      const corrected = "Shared draft corrected after comparison";
      if (input === "local") editOp().setText(corrected);
      else {
        // Feed the actual producer's updates into another Yjs editor and relay its result.
        const peer = openShared(updates, false, "").doc;
        applyLocalText(peer, corrected);
        const u = toB64(Y.encodeStateAsUpdate(peer));
        updates.push(u);
        __editTest.handle({ t: "edit.update", sid: "demo-a", u, seq: updates.length - 1 });
        peer.destroy();
      }
      assert.equal(editStore().get().text, corrected);
      assert.equal(localStorage.getItem(draftKey("demo-a", 2)), corrected);
      await editOp().backfill();
      assert.deepEqual(posted.map((request) => request.base_version), [1, 2]);
      assert.equal(posted[1].minutes, corrected);
      assert.equal(localStorage.length, 0);
      assert.equal(editStore().get().open, false);
      assert.equal(wsStore().get().currentVersion, 3);
      assert.equal(wsStore().get().currentMinutesRaw, corrected);
      await editOp().start();
      assert.equal(editStore().get().shared, true);
      __editTest.handle({ t: "edit.state", sid: "demo-a", base: 3, updates, seed: false });
      assert.equal(editStore().get().original, corrected);
      assert.equal(editStore().get().text, corrected);
      assert.equal(editStore().get().rebasedFrom, null);
      assert.equal(localStorage.length, 0);
    });
  }

  it("consumes the recovery key when another shared save advances the editor base", async () => {
    select("demo-a");
    liveStore.set({ link: "up" });
    await editOp().start();
    __editTest.handle({ t: "edit.state", sid: "demo-a", base: 1, updates: [], seed: true });
    editOp().setText("Shared draft before comparison");
    mock.method(wsOp(), "refreshDoc", async () => {});
    const bases: unknown[] = [];
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      if (!String(url).endsWith("/minutes/edit")) return success(String(url));
      bases.push(JSON.parse(String(init?.body)).base_version);
      return bases.length === 1
        ? Response.json({ ok: false, current_version: 2, current_minutes: "Newest minutes" }, { status: 409 })
        : Response.json({ ok: true, version: 4, base_version: 3 });
    });
    await editOp().backfill();
    __editTest.handle({ t: "edit.saved", sid: "demo-a", version: 3 });
    editOp().setText("Shared corrected draft");
    await editOp().backfill();
    assert.deepEqual(bases, [1, 3]);
    assert.equal(localStorage.length, 0);
    assert.equal(editStore().get().open, false);
  });

  it("a late shared recovery save preserves a newer draft after navigating away and back", async () => {
    select("demo-a");
    liveStore.set({ link: "up" });
    await editOp().start();
    __editTest.handle({ t: "edit.state", sid: "demo-a", base: 1, updates: [], seed: true });
    editOp().setText("Shared draft before comparison");
    mock.method(wsOp(), "refreshDoc", async () => {});
    mock.method(globalThis, "fetch", async (url: string) => String(url).endsWith("/minutes/edit")
      ? Response.json({ ok: false, current_version: 2, current_minutes: "Newest minutes" }, { status: 409 })
      : success(String(url)));
    await editOp().backfill();
    editOp().setText("Shared corrected draft");
    assert.equal(localStorage.getItem(draftKey("demo-a", 2)), "Shared corrected draft");
    const gate = deferred();
    mock.method(globalThis, "fetch", async (url: string) => String(url).endsWith("/minutes/edit")
      ? gate.promise : success(String(url)));
    const pending = editOp().backfill();
    select("demo-b");
    select("demo-a", "Newest minutes", 2);
    await editOp().start();
    assert.equal(editStore().get().text, "Shared corrected draft");
    editOp().setText("New independent draft");
    gate.resolve(Response.json({ ok: true, version: 3, base_version: 2 }));
    await pending;
    assert.equal(editStore().get().open, true);
    assert.equal(editStore().get().text, "New independent draft");
    assert.equal(localStorage.getItem(draftKey("demo-a", 2)), "New independent draft");
  });

  it("a late preview cannot add A's errors to B with identical text", async () => {
    select("demo-a");
    await editOp().start();
    const gate = deferred();
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) =>
      String(init?.body).includes("demo-a") ? gate.promise : success(String(url)));
    const pending = editOp().refreshPreview();
    select("demo-b");
    await editOp().start();
    gate.resolve(Response.json({ ok: true, html: "A preview", errors: ["A error"] }));
    await pending;
    assert.equal(editStore().get().sid, "demo-b");
    assert.deepEqual(editStore().get().errors, []);
    assert.notEqual(editStore().get().previewHtml, "A preview");
  });

  it("a failed preview clears the stale render and shows the cause", async () => {
    mock.method(globalThis, "fetch", async () =>
      Response.json({ ok: false, error: "Preview render failed" }, { status: 500 }));
    select("demo-a");
    await editOp().start();
    editStore().set({ previewHtml: "<p>Stale preview</p>", errors: [], msg: "" });
    await editOp().refreshPreview();
    const after = editStore().get();
    assert.equal(after.previewHtml, "");
    assert.ok(after.msg.includes("Preview render failed"), `msg was ${JSON.stringify(after.msg)}`);
  });

  it("a first preview failure leaves an error instead of endless loading", async () => {
    mock.method(globalThis, "fetch", async () =>
      Response.json({ ok: false, error: "Preview render failed" }, { status: 500 }));
    select("demo-a");
    await editOp().start();
    editStore().set({ previewHtml: "", errors: [], msg: "" });
    await editOp().refreshPreview();
    const after = editStore().get();
    assert.equal(after.previewHtml, "");
    assert.ok(after.errors.length > 0 || after.msg, "preview failure must surface an error");
  });

  it("a late preview failure cannot clear B's preview", async () => {
    select("demo-a");
    await editOp().start();
    const gate = deferred();
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) =>
      String(init?.body).includes("demo-a") ? gate.promise : success(String(url)));
    const pending = editOp().refreshPreview();
    select("demo-b");
    await editOp().start();
    gate.resolve(Response.json({ ok: false, error: "A preview failed" }, { status: 500 }));
    await pending;
    assert.equal(editStore().get().sid, "demo-b");
    assert.equal(editStore().get().msg, "");
  });

  it("a preview failure survives a rejected save instead of returning to loading", async () => {
    mock.method(globalThis, "fetch", async (url: string) => {
      if (String(url).endsWith("/minutes/preview"))
        return Response.json({ ok: false, error: "Preview render failed" }, { status: 500 });
      if (String(url).endsWith("/minutes/edit"))
        return Response.json({ ok: false, error: "Save rejected" }, { status: 500 });
      return success(String(url));
    });
    select("demo-a");
    await editOp().start();
    editOp().setText("Edited minutes");
    editStore().set({ previewHtml: "<p>Stale preview</p>", errors: [], msg: "", previewError: "" });
    await editOp().refreshPreview();
    assert.equal(editStore().get().previewHtml, "");
    assert.ok(editStore().get().previewError.includes("Preview render failed"),
      `previewError was ${JSON.stringify(editStore().get().previewError)}`);
    await editOp().backfill();
    const after = editStore().get();
    assert.equal(after.previewHtml, "");
    assert.ok(after.previewError.includes("Preview render failed"),
      `previewError was ${JSON.stringify(after.previewError)}`);
    assert.ok(after.msg.includes("Save rejected"), `msg was ${JSON.stringify(after.msg)}`);
  });

  for (const status of [200, 409, 422]) {
    it(`a late ${status} save response cannot close or rebase B's shared editor`, async () => {
      select("demo-a");
      await editOp().start();
      editOp().setText("A edited minutes");
      const gate = deferred();
      const refresh = mock.method(wsOp(), "refreshDoc", async () => {});
      mock.method(globalThis, "fetch", async (url: string) =>
        String(url).endsWith("/minutes/edit") ? gate.promise : success(String(url)));
      const pending = editOp().backfill();
      select("demo-b", "B minutes");
      liveStore.set({ link: "up" });
      await editOp().start();
      __editTest.handle({ t: "edit.state", sid: "demo-b", base: 1, updates: [], seed: true });
      gate.resolve(Response.json(status === 200
        ? { ok: true, version: 2, base_version: 1, title_changed: true, wiki_existing: true }
        : { ok: false, error: "A error", errors: ["A error"], current_version: 2, current_minutes: "A newest" },
      { status }));
      await pending;
      assert.equal(editStore().get().sid, "demo-b");
      assert.equal(editStore().get().open, true);
      assert.equal(editStore().get().base, 1);
      assert.equal(__editTest.sid(), "demo-b");
      assert.equal(__editTest.text(), "B minutes");
      assert.deepEqual(editStore().get().errors, []);
      assert.equal(editStore().get().noteFor, null);
      assert.equal(refresh.mock.callCount(), 0);
    });
  }

  it("an old A save cannot affect a new A editor after navigating through B", async () => {
    select("demo-a");
    await editOp().start();
    editOp().setText("First draft");
    const gate = deferred();
    mock.method(globalThis, "fetch", async (url: string) =>
      String(url).endsWith("/minutes/edit") ? gate.promise : success(String(url)));
    const pending = editOp().backfill();
    select("demo-b");
    select("demo-a");
    await editOp().start();
    editOp().setText("New draft");
    gate.resolve(Response.json({ ok: true, version: 2, base_version: 1 }));
    await pending;
    assert.equal(editStore().get().open, true);
    assert.equal(editStore().get().text, "New draft");
    assert.equal(localStorage.getItem(draftKey("demo-a", 1)), "New draft");
  });

  it("navigation during the saved document refresh prevents wiki and detail actions on B", async () => {
    select("demo-a");
    await editOp().start();
    editOp().setText("A edited minutes");
    const gate = deferred();
    const requested = deferred();
    mock.method(globalThis, "fetch", async (url: string) => {
      if (String(url).endsWith("/minutes/edit")) return Response.json({
        ok: true, version: 2, base_version: 1, title_changed: true, wiki_existing: true,
      });
      if (String(url).includes("/minutes/html")) {
        requested.resolve(Response.json({}));
        return gate.promise;
      }
      return success(String(url));
    });
    const wiki = mock.method(wsOp(), "onWikiReflect", async () => {});
    const past = reg.past;
    let opened = 0;
    reg.past = { ...past, refreshSessions: async () => {}, openDetail: async () => { opened += 1; } } as typeof reg.past;
    try {
      const pending = editOp().backfill();
      await requested.promise;
      select("demo-b", "B minutes");
      await editOp().start();
      gate.resolve(Response.json({ ok: true, html: "A saved", version: 2 }));
      await pending;
      assert.equal(editStore().get().sid, "demo-b");
      assert.equal(wiki.mock.callCount(), 0);
      assert.equal(opened, 0);
      assert.equal(frames.length, 0);
    } finally { reg.past = past; }
  });

  it("updating a saved title patches the header without reopening a detail view", async () => {
    select("demo-a");
    await editOp().start();
    editOp().setText("Edited title");
    mock.method(wsOp(), "refreshDoc", async () => {});
    mock.method(wsOp(), "refreshChat", async () => {});
    const session = { session_id: "demo-a", title: "Demo original title", minutes_current_version: 1 };
    pastStore.set({ selected: session, sessions: [session] });
    mock.method(globalThis, "fetch", async (url: string) => Response.json(String(url).includes("/session?")
      ? { ok: true, session: { ...session, title: "Demo revised title", minutes_current_version: 2 } }
      : { ok: true, version: 2, base_version: 1, title_changed: true, title: "Demo revised title" }));
    const past = reg.past;
    let opened = 0;
    reg.past = { ...past, refreshSessions: async () => {}, openDetail: async () => { opened += 1; } } as typeof reg.past;
    try {
      await editOp().backfill();
      assert.equal(opened, 0);
      assert.equal(editStore().get().noteFor, "demo-a");
      assert.equal(pastStore.get().selected?.title, "Demo revised title");
    } finally { reg.past = past; }
  });

  it("a late wiki request cannot open A's confirmation dialog on B", async () => {
    select("demo-a");
    const gate = deferred();
    mock.method(globalThis, "fetch", async () => gate.promise);
    const pending = wsOp().onWikiReflect();
    select("demo-b");
    wsStore().set({ wikiLine: "B wiki", wikiOpen: false });
    gate.resolve(Response.json({ ok: true, needs_confirm: [{ label: "A confirmation" }] }));
    await pending;
    assert.equal(wsStore().get().wikiLine, "B wiki");
    assert.equal(wsStore().get().wikiOpen, false);
  });

  it("a late chat refresh stays invalid after navigating A to B and back to A", async () => {
    select("demo-a");
    const gate = deferred();
    mock.method(globalThis, "fetch", async () => gate.promise);
    const pending = wsOp().refreshChat();
    select("demo-b");
    select("demo-a");
    wsStore().set({ chatMessages: [], lastFetchStage: "review_pending" });
    gate.resolve(Response.json({ ok: true, messages: [{ id: "old-a", role: "system" }] }));
    await pending;
    assert.deepEqual(wsStore().get().chatMessages, []);
    assert.equal(wsStore().get().lastFetchStage, "review_pending");
  });

  it("shows the renderer log on failure and ignores a late failure after switching meetings", async () => {
    select("demo-a");
    mock.method(globalThis, "fetch", async () => Response.json({
      ok: false, error: "Synthetic failure", log: "first line\nSynthetic renderer reason\n",
    }));
    await wsOp().onHwpxRender();
    assert.match(wsStore().get().hwpxStatus, /Synthetic failure.*Synthetic renderer reason/);
    assert.equal(wsStore().get().hwpxBusy, false);
    const gate = deferred();
    mock.method(globalThis, "fetch", async () => gate.promise);
    const pending = wsOp().onHwpxRender();
    select("demo-b");
    wsStore().set({ hwpxStatus: "B rendering", hwpxBusy: true });
    gate.resolve(Response.json({ ok: false, error: "Late A failure", log: "A log" }));
    await pending;
    assert.equal(wsStore().get().hwpxStatus, "B rendering");
    assert.equal(wsStore().get().hwpxBusy, true);
  });
});
