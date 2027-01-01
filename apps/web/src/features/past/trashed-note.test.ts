// 휴지통으로 옮겨진 열린 회의(#280): 노트는 읽기 전용·재시도 중단·목록 수 일치, 복원하면 다시 편집.
import { afterEach, beforeEach, describe, it } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { reg } from "../../registry.ts";
import { ApiError, isGoneError } from "../../lib/api.ts";
import { bucketOf } from "../../lib/policy.ts";
import { noteInfoServers, unitsOf } from "../note/info-sync-fake.ts";
import type { Session } from "../../types.ts";
import { memoLinesOn, memoRead } from "../note/memo-sync-fake.ts";

const originalReg = { ...reg };
const originalFetch = globalThis.fetch;
const originalLocation = (globalThis as Record<string, unknown>).location;
const originalWindow = (globalThis as Record<string, unknown>).window;

function session(id: string, status = "completed"): Session {
  return { session_id: id, title: `회의 ${id}`, status, status_bucket: "active" };
}

/** URL 경로별로 답하는 가짜 회의 서버. */
function mockMeetings(routes: Record<string, (body: Record<string, unknown>) => { status: number; payload: unknown }>) {
  globalThis.fetch = (async (url: unknown, init?: { method?: string; body?: string }) => {
    const parsed = new URL(String(url), "http://localhost");
    const key = `${init?.method ?? "GET"} ${parsed.pathname}${parsed.search}`;
    for (const [prefix, handler] of Object.entries(routes)) {
      if (key.startsWith(prefix)) {
        const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : {};
        const { status, payload } = handler(body);
        return Response.json(payload, { status });
      }
    }
    return Response.json({ ok: false, error: "모르는 요청" }, { status: 500 });
  }) as typeof fetch;
}

describe("trashed open note", () => {
  beforeEach(() => {
    Object.assign(reg, originalReg);
    (globalThis as Record<string, unknown>).location = { hash: "" };
    (globalThis as Record<string, unknown>).window = {
      setTimeout: () => 0,
      clearTimeout: () => {},
      addEventListener: () => {},
      removeEventListener: () => {},
    };
    const storage = new Map<string, string>();
    Object.defineProperty(globalThis, "sessionStorage", { configurable: true, value: {
      getItem: (key: string) => storage.get(key) ?? null,
      setItem: (key: string, value: string) => { storage.set(key, value); },
      removeItem: (key: string) => { storage.delete(key); },
    } });
    Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
      getItem: (key: string) => storage.get(key) ?? null,
      setItem: (key: string, value: string) => { storage.set(key, value); },
      removeItem: (key: string) => { storage.delete(key); },
    } });
    reg.flow = {} as typeof reg.flow;
    reg.wsPast = {
      sid: () => null, bind: () => {}, reveal: () => {}, hide: () => {}, onStageChange: () => {},
      refreshChat: async () => {}, refreshDoc: async () => {}, refreshWikiStatus: async () => {},
    };
  });

  afterEach(() => {
    Object.assign(reg, originalReg);
    globalThis.fetch = originalFetch;
    (globalThis as Record<string, unknown>).location = originalLocation;
    (globalThis as Record<string, unknown>).window = originalWindow;
    Reflect.deleteProperty(globalThis, "sessionStorage");
    Reflect.deleteProperty(globalThis, "localStorage");
  });

  it("trash rejections never retry: 404/410 stop the saver, other failures keep retrying", () => {
    assert.equal(isGoneError(new ApiError("녹음 세션을 찾을 수 없습니다.", 404, {})), true);
    assert.equal(isGoneError(new ApiError("gone", 410, {})), true);
    assert.equal(isGoneError(new ApiError("바쁨", 409, {})), false);
    assert.equal(isGoneError(new ApiError("서버 오류", 500, {})), false);
    assert.equal(isGoneError(new TypeError("끊김")), false);
  });

  it("another screen's delete locks the open note and keeps the list count in sync", async () => {
    const { markTrashed, pastStore } = await import("./past-store.ts");
    pastStore.set({
      sessions: [session("s1"), session("s2"), session("s3")],
      total: 3,
      listStatus: "총 3건 중 3건 표시",
      selected: session("s2"),
      viewSid: "s2",
      trashedSid: null,
      detailError: "",
    });
    markTrashed("s2");
    const st = pastStore.get();
    assert.equal(st.sessions.length, 2);
    assert.equal(st.total, 2);
    assert.equal(st.listStatus, "총 2건 중 2건 표시");
    assert.equal(st.selected?.status, "deleted");
    assert.equal(bucketOf(st.selected), "deleted");
    assert.equal(st.trashedSid, "s2");
    assert.equal(st.detailError, "");
  });

  it("deleting my own open meeting locks my note too, without waiting for the live notice", async () => {
    const { onDeleteConfirm, openDeleteDialog, pastStore } = await import("./past-store.ts");
    mockMeetings({
      "POST /api/meetings/delete": () => ({ status: 200, payload: { ok: true, session_id: "s1" } }),
      "GET /api/meetings/sessions": () => ({
        status: 200,
        payload: { ok: true, sessions: [session("s2"), session("s3")], total: 2 },
      }),
    });
    pastStore.set({
      sessions: [session("s1"), session("s2"), session("s3")],
      total: 3,
      listStatus: "총 3건 중 3건 표시",
      selected: session("s1"),
      viewSid: "s1",
      trashedSid: null,
      detailError: "",
    });
    openDeleteDialog("s1", "회의 s1");
    await onDeleteConfirm();
    const st = pastStore.get();
    assert.equal(st.trashedSid, "s1");
    assert.equal(bucketOf(st.selected), "deleted");
    assert.equal(st.sessions.length, 2);
    assert.equal(st.total, 2);
    assert.equal(st.listStatus, "총 2건 중 2건 표시");
  });

  it("a failed detail load clears the stale meeting and shows a retryable error", async () => {
    const store = await import("./past-store.ts");
    const { detailCache } = await import("./prefetch.ts");
    detailCache.delete("stale-a");
    detailCache.delete("stale-b");
    store.pastStore.set({
      sessions: [session("stale-a")],
      total: 1,
      listStatus: "총 1건 중 1건 표시",
      selected: session("stale-a"),
      viewSid: "stale-a",
      trashedSid: null,
      detailError: "",
      restoreOffer: null,
    });
    globalThis.fetch = (async () => { throw new TypeError("Failed to fetch"); }) as typeof fetch;
    await store.openDetail("stale-b");
    const failed = store.pastStore.get();
    assert.equal(failed.viewSid, "stale-b");
    assert.equal(failed.selected, null);
    assert.ok(failed.detailError, "the failed load leaves an error, not a silent stale detail");
    mockMeetings({
      "GET /api/meetings/session": () => ({ status: 200, payload: { ok: true, session: session("stale-b") } }),
    });
    await store.openDetail(failed.viewSid!);
    const retried = store.pastStore.get();
    assert.equal(retried.selected?.session_id, "stale-b");
    assert.equal(retried.detailError, "");
  });

  it("the load-error screen keeps the mobile list-return control", () => {
    const src = readFileSync(join(import.meta.dirname, "MeetingList.tsx"), "utf8");
    const branchAt = src.indexOf("if (detailError && viewSid)");
    assert.notEqual(branchAt, -1, "error branch exists in PastNote");
    const branch = src.slice(branchAt, branchAt + 2000);
    assert.ok(branch.includes("목록으로"), "error screen keeps the list-return label");
    assert.ok(branch.includes("setMobileView"), "list-return control returns to the list");
  });

  it("a failed mobile open keeps list navigation and a working retry", async () => {
    const store = await import("./past-store.ts");
    const { detailCache } = await import("./prefetch.ts");
    detailCache.delete("mob-a");
    detailCache.delete("mob-b");
    store.pastStore.set({
      sessions: [session("mob-a"), session("mob-b")],
      total: 2,
      listStatus: "총 2건 중 2건 표시",
      selected: session("mob-a"),
      viewSid: "mob-a",
      mobileView: "detail",
      trashedSid: null,
      detailError: "",
      restoreOffer: null,
    });
    // 좁은 화면: 목록으로 돌아갔다가 닿지 않는 회의 B를 두드린다.
    store.setMobileView("list");
    globalThis.fetch = (async () => { throw new TypeError("Failed to fetch"); }) as typeof fetch;
    await store.openDetail("mob-b");
    const failed = store.pastStore.get();
    assert.equal(failed.viewSid, "mob-b");
    assert.equal(failed.selected, null);
    assert.ok(failed.detailError, "the failed load leaves an error, not a silent stale detail");
    assert.equal(failed.mobileView, "detail");
    // 오류 화면의 「목록으로」는 다시 시도 대상을 잃지 않는다.
    store.setMobileView("list");
    const back = store.pastStore.get();
    assert.equal(back.mobileView, "list");
    assert.equal(back.viewSid, "mob-b");
    assert.ok(back.detailError, "going back to the list keeps the retryable error");
    mockMeetings({
      "GET /api/meetings/session": () => ({ status: 200, payload: { ok: true, session: session("mob-b") } }),
    });
    await store.openDetail(back.viewSid!);
    const retried = store.pastStore.get();
    assert.equal(retried.selected?.session_id, "mob-b");
    assert.equal(retried.detailError, "");
  });

  it("restore clears the banner and offers the trashed-period memo once", async () => {
    const store = await import("./past-store.ts");
    const notes = await import("../note/note-store.ts");
    const trashed: Session = { ...session("s1"), status: "deleted", status_bucket: "deleted" };
    const infos = noteInfoServers((sid) => unitsOf(session(sid)));
    mockMeetings({
      "POST /api/meetings/restore": () => ({ status: 200, payload: { ok: true, session_id: "s1" } }),
      "GET /api/meetings/sessions": () => ({
        status: 200,
        payload: { ok: true, sessions: [session("s1"), session("s2")], total: 2 },
      }),
      "GET /api/meetings/session": () => ({ status: 200, payload: { ok: true, session: session("s1") } }),
      "GET /api/meetings/inputs": () => ({
        status: 200,
        payload: { ok: true, memo_blocks: [{ id: "b1", text: "서버에 남은 줄" }], ...memoRead([{ id: "b1", text: "서버에 남은 줄" }]), participants_text: "", ...infos.inputs("s1") },
      }),
    });
    store.pastStore.set({
      sessions: [session("s2")],
      total: 1,
      listStatus: "총 1건 중 1건 표시",
      selected: trashed,
      viewSid: "s1",
      trashedSid: "s1",
      detailError: "",
      restoreOffer: null,
    });
    // 휴지통 띠가 걸린 동안 화면에 둔 글(서버에 닿지 않았다).
    notes.noteStore.set({
      sid: "s1",
      blocks: [{ id: "b1", text: "서버에 남은 줄 [휴지통에서 덧붙임]", clockTs: null, audioSec: null, source: "post", updatedTs: null }],
    });
    await store.restoreSession("s1");
    const st = store.pastStore.get();
    assert.equal(st.trashedSid, null);
    assert.notEqual(st.selected?.status, "deleted");
    assert.ok(st.restoreOffer);
    assert.equal(st.restoreOffer?.sid, "s1");
    store.acceptRestoreOffer();
    assert.equal(store.pastStore.get().restoreOffer, null);
  });
});

describe("trashed note review follow-ups", () => {
  beforeEach(() => {
    Object.assign(reg, originalReg);
    (globalThis as Record<string, unknown>).location = { hash: "" };
    (globalThis as Record<string, unknown>).window = {
      setTimeout: () => 0,
      clearTimeout: () => {},
      addEventListener: () => {},
      removeEventListener: () => {},
    };
    const storage = new Map<string, string>();
    Object.defineProperty(globalThis, "sessionStorage", { configurable: true, value: {
      getItem: (key: string) => storage.get(key) ?? null,
      setItem: (key: string, value: string) => { storage.set(key, value); },
      removeItem: (key: string) => { storage.delete(key); },
    } });
    Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
      getItem: (key: string) => storage.get(key) ?? null,
      setItem: (key: string, value: string) => { storage.set(key, value); },
      removeItem: (key: string) => { storage.delete(key); },
    } });
    reg.flow = {} as typeof reg.flow;
    reg.wsPast = {
      sid: () => null, bind: () => {}, reveal: () => {}, hide: () => {}, onStageChange: () => {},
      refreshChat: async () => {}, refreshDoc: async () => {}, refreshWikiStatus: async () => {},
    };
  });

  afterEach(() => {
    Object.assign(reg, originalReg);
    globalThis.fetch = originalFetch;
    (globalThis as Record<string, unknown>).location = originalLocation;
    (globalThis as Record<string, unknown>).window = originalWindow;
    Reflect.deleteProperty(globalThis, "sessionStorage");
    Reflect.deleteProperty(globalThis, "localStorage");
  });

  it("a second deletion of an unselected row keeps the open note's banner and draft", async () => {
    const store = await import("./past-store.ts");
    const notes = await import("../note/note-store.ts");
    let hides = 0;
    reg.wsPast = { ...(reg.wsPast as object), hide: () => { hides += 1; } } as typeof reg.wsPast;
    store.pastStore.set({
      sessions: [session("s1"), session("s2")],
      total: 2,
      listStatus: "총 2건 중 2건 표시",
      selected: session("s1"),
      viewSid: "s1",
      trashedSid: null,
      detailError: "",
      restoreOffer: null,
    });
    notes.noteStore.set({
      sid: "s1",
      loaded: true,
      info: { title: "지운 뒤 적은 제목", projectValue: "", projectEtc: "", venue: "지운 뒤 적은 장소", agenda: "", meetingPurpose: "auto", authorModel: "spark", participantsStatus: "", participantsText: "지운 뒤 적은 참석자" },
      blocks: [{ id: "b1", text: "서버에 남은 줄 [휴지통에서 덧붙임]", clockTs: null, audioSec: null, source: "post", updatedTs: null }],
    });
    // Open meeting A is deleted: banner, read-only marker, frozen saver, kept typing.
    store.markTrashed("s1");
    assert.equal(store.pastStore.get().trashedSid, "s1");
    assert.equal(hides, 1);
    assert.equal(notes.isNoteFrozen("s1"), true);
    // Another listed meeting B is deleted while A stays open: list only.
    store.markTrashed("s2");
    const st = store.pastStore.get();
    assert.equal(st.sessions.length, 0);
    assert.equal(st.total, 0);
    assert.equal(st.listStatus, "회의가 없습니다.");
    assert.equal(st.trashedSid, "s1");
    assert.equal(st.selected?.session_id, "s1");
    assert.equal(bucketOf(st.selected), "deleted");
    assert.equal(hides, 1);
    assert.deepEqual(notes.noteStore.get().blocks.map((b) => b.text), ["서버에 남은 줄 [휴지통에서 덧붙임]"]);
    assert.equal(notes.noteStore.get().info.title, "지운 뒤 적은 제목");
    assert.equal(notes.noteStore.get().info.venue, "지운 뒤 적은 장소");
    assert.equal(notes.noteStore.get().info.participantsText, "지운 뒤 적은 참석자");
    assert.equal(notes.isNoteFrozen("s1"), true);
    assert.equal(notes.isNoteFrozen("s2"), false);
    notes.unfreezeNoteSaves("s1");
    notes.discardRetainedNote("s1"); // This test does not own a later restoration choice.
  });

  it("a pending retry is frozen on trash and the accepted offer saves the preserved line", async () => {
    const store = await import("./past-store.ts");
    const notes = await import("../note/note-store.ts");
    const pending = new Map<number, () => void>();
    let seq = 500;
    (globalThis as Record<string, unknown>).window = {
      setTimeout: ((fn: () => void) => { seq += 1; pending.set(seq, fn); return seq; }) as typeof setTimeout,
      clearTimeout: ((id: number) => { pending.delete(Number(id)); }) as typeof clearTimeout,
      addEventListener: () => {},
      removeEventListener: () => {},
    };
    const flushTimers = async () => {
      const fns = [...pending.values()];
      pending.clear();
      for (const fn of fns) fn();
      await new Promise((r) => setImmediate(r));
      await new Promise((r) => setImmediate(r));
    };
    const infos = noteInfoServers((sid) => unitsOf(session(sid)));
    let serverMemo: unknown = [{ id: "b1", text: "서버에 남은 줄" }];
    const memoPosts: string[] = [];
    let memoCalls = 0;
    mockMeetings({
      "POST /api/meetings/restore": () => ({ status: 200, payload: { ok: true, session_id: "s1" } }),
      "GET /api/meetings/sessions": () => ({
        status: 200,
        payload: { ok: true, sessions: [session("s1"), session("s2")], total: 2 },
      }),
      "GET /api/meetings/session": () => ({ status: 200, payload: { ok: true, session: session("s1") } }),
      "GET /api/meetings/inputs": () => ({
        status: 200,
        payload: { ok: true, memo_blocks: serverMemo, ...memoRead(serverMemo), participants_text: "", ...infos.inputs("s1") },
      }),
      "POST /api/meetings/memo": (body) => {
        const saved = infos.memo(body);
        if (saved) return { status: 200, payload: saved };
        memoCalls += 1;
        if (memoCalls === 1) return { status: 500, payload: { ok: false, error: "일시 오류" } };
        memoPosts.push(JSON.stringify(body));
        const out = memoLinesOn(serverMemo, body);
        serverMemo = out.blocks;
        return { status: out.status, payload: out.data };
      },
    });
    store.pastStore.set({
      sessions: [session("s1"), session("s2")],
      total: 2,
      listStatus: "총 2건 중 2건 표시",
      selected: session("s1"),
      viewSid: "s1",
      trashedSid: null,
      detailError: "",
      restoreOffer: null,
    });
    await notes.bindNote(session("s1"), []);
    notes.noteMemo.updateText("b1", "서버에 남은 줄 [휴지통에서 덧붙임]");
    await flushTimers();
    assert.equal(memoCalls, 1);
    assert.ok(pending.size > 0, "retry waits after a transient failure");
    store.markTrashed("s1");
    assert.equal(notes.isNoteFrozen("s1"), true);
    await flushTimers();
    assert.equal(memoCalls, 1, "the frozen note drops its pending retry");
    assert.deepEqual(notes.noteStore.get().blocks.map((b) => b.text), ["서버에 남은 줄 [휴지통에서 덧붙임]"]);
    await store.restoreSession("s1");
    const st = store.pastStore.get();
    assert.equal(st.trashedSid, null);
    assert.equal(notes.isNoteFrozen("s1"), false);
    assert.deepEqual(notes.noteStore.get().blocks.map((b) => b.text), ["서버에 남은 줄"]);
    assert.ok(st.restoreOffer, "kept draft is offered once");
    assert.equal(st.restoreOffer?.sid, "s1");
    assert.deepEqual(st.restoreOffer?.blocks.map((b) => b.text), ["서버에 남은 줄 [휴지통에서 덧붙임]"]);
    assert.equal(memoPosts.length, 0, "no draft write before acceptance");
    store.acceptRestoreOffer();
    assert.equal(store.pastStore.get().restoreOffer, null);
    assert.deepEqual(notes.noteStore.get().blocks.map((b) => b.text), ["서버에 남은 줄 [휴지통에서 덧붙임]"]);
    await flushTimers();
    assert.deepEqual(memoRead(serverMemo).memo_lines.map((l) => l.value.text), ["서버에 남은 줄 [휴지통에서 덧붙임]"], "the preserved line is saved on its own line");
    notes.noteMemo.updateText("b1", "서버에 남은 줄 [휴지통에서 덧붙임] [복원 뒤 추가]");
    await flushTimers();
    assert.deepEqual(memoRead(serverMemo).memo_lines.map((l) => l.value.text), ["서버에 남은 줄 [휴지통에서 덧붙임] [복원 뒤 추가]"], "post-restore edit saves");
  });

  it("accepting an offer for another meeting never writes the current note", async () => {
    const store = await import("./past-store.ts");
    const notes = await import("../note/note-store.ts");
    const pending = new Map<number, () => void>();
    let seq = 900;
    (globalThis as Record<string, unknown>).window = {
      setTimeout: ((fn: () => void) => { seq += 1; pending.set(seq, fn); return seq; }) as typeof setTimeout,
      clearTimeout: ((id: number) => { pending.delete(Number(id)); }) as typeof clearTimeout,
      addEventListener: () => {},
      removeEventListener: () => {},
    };
    let posted = 0;
    mockMeetings({
      "POST /api/meetings/memo": () => { posted += 1; return { status: 200, payload: { ok: true } }; },
    });
    store.pastStore.set({
      restoreOffer: null,
    });
    notes.retainNoteInfo("s1", { ...notes.noteStore.get().info, title: "s1 휴지통 시절 글" }, { title: "s1 휴지통 시절 글" });
    const selected = notes.retainedNotes("s1")[0];
    assert.ok(selected);
    store.pastStore.set({
      restoreOffer: { sid: "s1", entry: selected, blocks: [{ id: "b1", text: "s1 휴지통 시절 글", clockTs: null, audioSec: null, source: "post", updatedTs: null }] },
    });
    notes.noteStore.set({
      sid: "s2",
      loaded: true,
      info: { title: "회의 s2", projectValue: "", projectEtc: "", venue: "", agenda: "", meetingPurpose: "auto", authorModel: "spark", participantsStatus: "", participantsText: "" },
      blocks: [{ id: "b9", text: "다른 회의 글", clockTs: null, audioSec: null, source: "post", updatedTs: null }],
    });
    notes.unfreezeNoteSaves("s2");
    store.acceptRestoreOffer();
    assert.equal(store.pastStore.get().restoreOffer, null);
    assert.deepEqual(notes.noteStore.get().blocks.map((b) => b.text), ["다른 회의 글"]);
    for (const fn of [...pending.values()]) fn();
    pending.clear();
    await new Promise((r) => setImmediate(r));
    await new Promise((r) => setImmediate(r));
    assert.equal(posted, 0);
    notes.discardRetainedNote("s1");
  });
});
