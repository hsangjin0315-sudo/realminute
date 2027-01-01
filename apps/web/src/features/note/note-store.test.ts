import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import type { Session } from "../../types.ts";
import { memoRead } from "./memo-sync-fake.ts";
import {
  bindNote, handOffNote, noteStore, noteUnsaved, onNoteGone, onNoteLoaded, refreshNoteInfo, retainedNotes, retryNoteLoad, setNoteInfo,
} from "./note-store.ts";
import { noteInfoServers, unitsOf } from "./info-sync-fake.ts";

const sidFor = (n: string) => `s1-${n}`;
const session = (sid: string): Session => ({
  session_id: sid, title: "t", project: "", project_source: "", project_id: "",
  venue: "", author_model: "spark", status: "done",
} as unknown as Session);

const savedWire = (text: string) => [{
  id: "b1", text, clock_ts: null, audio_sec: null, source: "post", updated_ts: null,
}];

let posts: { url: string; init?: RequestInit }[];
let store: Map<string, string>;

const tick = () => new Promise((resolve) => setTimeout(resolve, 10));

const plainInfos = noteInfoServers();

describe("inputs load failure shows an error with retry", () => {
  let inputs: (sid: string) => Response;
  const okInputs = (text: string | null) =>
    Response.json({ ok: true, memo_blocks: text === null ? [] : savedWire(text), ...memoRead(text === null ? [] : savedWire(text)), participants_text: "", ...plainInfos.inputs("s") });
  const failInputs = (status: number) =>
    Response.json({ ok: false, error: "synthetic inputs failure" }, { status });

  beforeEach(async () => {
    posts = [];
    store = new Map();
    inputs = () => okInputs("확인된 줄");
    (globalThis as unknown as Record<string, unknown>).window = {
      setTimeout: () => 1 + Math.random(),
      clearTimeout: () => {},
      addEventListener: () => {},
    };
    (globalThis as unknown as Record<string, unknown>).localStorage = {
      getItem: (k: string) => store.get(k) ?? null,
      setItem: (k: string, v: string) => { store.set(k, v); },
      removeItem: (k: string) => { store.delete(k); },
      clear: () => store.clear(),
    } as unknown as Storage;
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const u = String(url);
      if (u.startsWith("/api/meetings/inputs")) {
        const sid = new URL(u, "http://localhost").searchParams.get("session_id")!;
        return inputs(sid);
      }
      posts.push({ url: u, init });
      return Response.json({ ok: true, session_id: "s", stored: {}, saved_at: "" });
    });
    await bindNote(null, []);
    posts = [];
  });
  afterEach(() => {
    mock.restoreAll();
  });

  it("a 500 on first open is an error with retry, not an empty note", async () => {
    inputs = () => failInputs(500);
    const sid = sidFor("inputs-500");
    await bindNote(session(sid), []);
    const st = noteStore.get();
    assert.equal(st.sid, sid);
    assert.equal(st.loaded, false);
    assert.match(st.inputsError, /불러오지 못했습니다/);
    assert.ok(!st.blocks.some((b) => b.text === "확인된 줄"));
    assert.equal(st.memoMsg, "");

    inputs = () => okInputs("확인된 줄");
    await retryNoteLoad();
    const retried = noteStore.get();
    assert.equal(retried.sid, sid);
    assert.equal(retried.loaded, true);
    assert.equal(retried.inputsError, "");
    assert.equal(retried.blocks[0].text, "확인된 줄");
  });

  it("a network failure on first open is an error with retry, not an empty note", async () => {
    inputs = () => { throw new TypeError("synthetic disconnect"); };
    const sid = sidFor("inputs-net");
    await bindNote(session(sid), []);
    const st = noteStore.get();
    assert.equal(st.loaded, false);
    assert.match(st.inputsError, /불러오지 못했습니다/);

    inputs = () => okInputs("확인된 줄");
    await retryNoteLoad();
    assert.equal(noteStore.get().loaded, true);
    assert.equal(noteStore.get().blocks[0].text, "확인된 줄");
  });

  it("an empty inputs response is still an empty loaded note", async () => {
    inputs = () => okInputs(null);
    const sid = sidFor("inputs-empty");
    await bindNote(session(sid), []);
    const st = noteStore.get();
    assert.equal(st.loaded, true);
    assert.equal(st.inputsError, "");
    assert.deepEqual(st.blocks.map((b) => b.text), [""]);
  });

  it("a failed reload keeps the last confirmed memo, and a line kept on this device is offered once the read succeeds", async () => {
    const a = sidFor("inputs-keep-a");
    const b = sidFor("inputs-keep-b");
    inputs = (sid) => okInputs(sid === a ? "줄 A" : "줄 B");
    await bindNote(session(a), []);
    assert.equal(noteStore.get().blocks[0].text, "줄 A");
    await bindNote(session(b), []);
    assert.equal(noteStore.get().blocks[0].text, "줄 B");

    store.set(`rmh:memo-kept:${a}`, JSON.stringify([{ id: "b9", text: "로컬 초안 A" }]));
    inputs = (sid) => {
      if (sid !== a) return okInputs("줄 B");
      throw new TypeError("synthetic disconnect");
    };
    await bindNote(session(a), []);
    const st = noteStore.get();
    assert.equal(st.sid, a);
    assert.equal(st.loaded, false);
    assert.match(st.inputsError, /불러오지 못했습니다/);
    assert.equal(st.blocks[0].text, "줄 A");
    assert.ok(store.get(`rmh:memo-kept:${a}`));

    inputs = (sid) => okInputs(sid === a ? "줄 A 새로" : "줄 B");
    await retryNoteLoad();
    const retried = noteStore.get();
    assert.equal(retried.sid, a);
    assert.equal(retried.loaded, true);
    assert.equal(retried.inputsError, "");
    assert.equal(retried.blocks[0].text, "줄 A 새로");
    assert.deepEqual(retainedNotes(a).find((n) => n.kind === "memo")?.blocks.map((b) => b.text), ["로컬 초안 A"]);
    assert.equal(posts.filter((p) => p.url === "/api/meetings/memo").length, 0, "kept text is offered, never written on its own");
  });

  it("a 404 inputs read reports deletion instead of a retryable error", async () => {
    const gone: string[] = [];
    const offGone = onNoteGone((sid) => { gone.push(sid); });
    try {
      inputs = () => failInputs(404);
      const sid = sidFor("inputs-gone");
      await bindNote(session(sid), []);
      assert.deepEqual(gone, [sid]);
      assert.equal(noteStore.get().inputsError, "");
      assert.equal(noteStore.get().loaded, false);
    } finally {
      offGone();
    }
  });

  it("two deletion listeners coexist and one fault never silences the other", async () => {
    const first: string[] = [];
    const second: Array<{ sid: string; restored: boolean | undefined }> = [];
    const offFirst = onNoteGone((sid) => { first.push(sid); });
    const offThrow = onNoteGone(() => { throw new Error("synthetic gone fault"); });
    const offSecond = onNoteGone((sid, restored) => { second.push({ sid, restored }); });
    try {
      inputs = () => failInputs(404);
      const sid = sidFor("inputs-gone-both");
      await bindNote(session(sid), []);
      assert.deepEqual(first, [sid]);
      assert.deepEqual(second, [{ sid, restored: false }]);
      offFirst();
      offThrow();
      const next = sidFor("inputs-gone-remaining");
      await bindNote(session(next), []);
      assert.deepEqual(first, [sid]);
      assert.deepEqual(second, [{ sid, restored: false }, { sid: next, restored: false }]);
    } finally {
      offFirst();
      offThrow();
      offSecond();
    }
  });

  it("a late inputs failure for A leaves B's note intact", async () => {
    const a = sidFor("inputs-late-a");
    const b = sidFor("inputs-late-b");
    let releaseA!: () => void;
    const gateA = new Promise<void>((resolve) => { releaseA = resolve; });
    inputs = (sid) => okInputs(sid === a ? "줄 A" : "줄 B");
    mock.restoreAll();
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const u = String(url);
      if (u.startsWith("/api/meetings/inputs")) {
        const sid = new URL(u, "http://localhost").searchParams.get("session_id")!;
        if (sid === a) {
          await gateA;
          return failInputs(500);
        }
        return okInputs("줄 B");
      }
      posts.push({ url: u, init });
      return Response.json({ ok: true, session_id: "s", stored: {}, saved_at: "" });
    });
    const pendingA = bindNote(session(a), []);
    for (let i = 0; i < 10; i++) await Promise.resolve();
    await bindNote(session(b), []);
    assert.equal(noteStore.get().blocks[0].text, "줄 B");
    releaseA();
    await pendingA;
    const st = noteStore.get();
    assert.equal(st.sid, b);
    assert.equal(st.loaded, true);
    assert.equal(st.inputsError, "");
    assert.equal(st.blocks[0].text, "줄 B");
  });
});

describe("edit-saved info lands on the note", () => {
  const guests = new Map<string, string>();
  let infos: ReturnType<typeof noteInfoServers>;
  beforeEach(async () => {
    posts = [];
    store = new Map();
    guests.clear();
    infos = noteInfoServers((sid) => unitsOf(session(sid) as unknown as Record<string, string>, guests.get(sid) ?? ""));
    (globalThis as unknown as Record<string, unknown>).window = {
      setTimeout: () => 1 + Math.random(),
      clearTimeout: () => {},
      addEventListener: () => {},
    };
    (globalThis as unknown as Record<string, unknown>).localStorage = {
      getItem: (k: string) => store.get(k) ?? null,
      setItem: (k: string, v: string) => { store.set(k, v); },
      removeItem: (k: string) => { store.delete(k); },
      clear: () => store.clear(),
    } as unknown as Storage;
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const u = String(url);
      const sid = new URL(u, "http://localhost").searchParams.get("session_id") ?? "";
      if (u.startsWith("/api/meetings/inputs") && u.includes("part=memo")) return Response.json({ ok: true, ...memoRead([]) });
      if (u.startsWith("/api/meetings/inputs") && u.includes("part=info")) return Response.json({ ok: true, ...infos.inputs(sid) });
      if (u.startsWith("/api/meetings/inputs")) return Response.json({ ok: true, memo_blocks: [], ...infos.inputs(sid) });
      posts.push({ url: u, init });
      const saved = infos.memo(init?.body ? JSON.parse(String(init.body)) : null);
      return Response.json(saved ?? { ok: true, session_id: "s", stored: {}, saved_at: "" });
    });
    await bindNote(null, []);
    posts = [];
  });
  afterEach(() => {
    mock.restoreAll();
  });

  it("reads the participants a minutes-header save stored, and a session signal reads the title", async () => {
    const sid = sidFor("edit-saved");
    guests.set(sid, "Old guest");
    await bindNote(session(sid), []);
    assert.equal(noteStore.get().info.participantsText, "Old guest");
    infos.of(sid).outside("participants", { text: "New guest", status: "" });
    refreshNoteInfo(sid);
    await tick();
    assert.equal(noteStore.get().info.participantsText, "New guest");
    assert.deepEqual((await handOffNote(sid)).changed, []);
    infos.of(sid).outside("title", "New title");
    refreshNoteInfo(sid);
    await tick();
    assert.equal(noteStore.get().info.title, "New title");
    assert.equal(noteStore.get().info.participantsText, "New guest");
  });

  it("an overlapping local edit is offered back, never dropped, when the saved value moves under it", async () => {
    const sid = sidFor("edit-dirty");
    guests.set(sid, "Old guest");
    await bindNote(session(sid), []);
    setNoteInfo({ participantsText: "Local guest" });
    assert.equal(noteUnsaved().info, true);
    infos.of(sid).outside("participants", { text: "New guest", status: "" });
    refreshNoteInfo(sid);
    await tick();
    assert.equal(noteStore.get().info.participantsText, "New guest");
    assert.equal(retainedNotes(sid).at(-1)?.changes.participantsText, "Local guest");
    refreshNoteInfo("another-sid");
    await tick();
    assert.equal(noteStore.get().info.participantsText, "New guest");
  });

  it("my unsaved etc project text is retained and offered when a teammate picks a fixed project", async () => {
    const sid = sidFor("project-pick");
    const projects = [{ id: "p1", label: "Example project one" }];
    const offered: string[] = [];
    onNoteLoaded((loaded) => offered.push(loaded));
    await bindNote({ ...session(sid), project: "Example project", project_source: "etc" } as Session, projects);
    infos.of(sid).outside("project", { project: "Example project", project_source: "etc", project_id: "" });
    refreshNoteInfo(sid);
    await tick();
    assert.equal(noteStore.get().info.projectEtc, "Example project");
    setNoteInfo({ projectEtc: "Example project phase 2" });
    infos.of(sid).outside("project", { project: "Example project one", project_source: "fixed", project_id: "p1" });
    offered.length = 0;
    refreshNoteInfo(sid);
    await tick();
    assert.equal(noteStore.get().info.projectValue, "p1", "the teammate's later pick is shown");
    assert.equal(retainedNotes(sid).at(-1)?.changes.projectEtc, "Example project phase 2", "my unsaved text is kept, not dropped");
    assert.deepEqual(offered, [sid], "the restore offer is raised for this meeting");
    assert.deepEqual((await handOffNote(sid)).changed, [], "nothing unsaved is left to carry");
    onNoteLoaded(() => {});
  });
});
