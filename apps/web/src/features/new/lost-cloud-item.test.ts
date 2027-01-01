import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { reg } from "../../registry.ts";
import { forgetIntake, sha256Hex } from "../../lib/intake.ts";
import { deviceNotices, noticeView } from "./device-notices.ts";
import { outbox, type OutChunk, type OutJob } from "../../lib/outbox.ts";
import { noteStore } from "../note/note-store.ts";
import { flowStore } from "./flow-store.ts";
import { adoptJob, attachStore, noticeAction, noticeAudio, pollJob, recoverLast } from "./flow.ts";
import { statusBarModel } from "./note-view.ts";
import { fakeWebLocks } from "./fake-web-locks.ts";
import { answerConfirms } from "../../lib/confirm-fake.ts";
import { closeUnansweredConfirm, recordToasts, type ShownToast } from "../../lib/notice-fakes.ts";

const initialFlow = structuredClone(flowStore.get());
const initialNote = structuredClone(noteStore.get());
const originalReg = { ...reg };
const globals = ["window", "navigator", "localStorage", "document"] as const;
const descriptors = globals.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));
const KEY = "demo-lost-cloud-item";
let jobs: Map<string, OutJob>;
let chunks: Map<string, OutChunk>;
let deletedJobs: string[];
let deletedChunks: string[];
let confirmCalls: string[];
let confirmAnswer: boolean;
let alerts: ShownToast[];
let stopWatching: () => void;
let reply: () => Response;
let finishPending: (() => Promise<void>) | undefined;
let webLocks: ReturnType<typeof fakeWebLocks>;

let sessionRows: Record<string, unknown>[] | null;
let sessionDetail: Record<string, unknown> | null;
const saved = (key = KEY, step: OutJob["step"] = "chunks"): OutJob => ({
  key, origin: "recording", sid: null, step, produced: 2, elapsedSec: 120,
  stopBody: { audience: "all", memo_blocks: [] }, forceShort: false, extraPaths: [], attachments: [],
  cloudStart: {
    title: "Synthetic weekly sync", recording_started_at: "2026-10-28T14:06:00+09:00",
    meeting_date: "2026-10-28", time_zone: "Asia/Seoul",
  },
  cloudSealed: true, cloudAfter: step === "discard" ? "discard" : "transcribe", bytes: 8, hadOffline: true, updatedAt: 1,
});
const entries = () => Object.values(deviceNotices.get().items);
const checked = async () => {
  for (let i = 0; i < 500 && entries().some((n) => n.state.kind === "cloud-lost" && n.state.server === "checking"); i++) {
    await new Promise((r) => setTimeout(r, 1));
  }
};

describe("a sealed cloud item the Worker no longer knows", () => {
  beforeEach(() => {
    flowStore.set(structuredClone(initialFlow));
    noteStore.set(structuredClone(initialNote));
    attachStore.set({ items: [] });
    deviceNotices.set({ items: {} });
    sessionRows = [];
    sessionDetail = null;
    finishPending = undefined;
    Object.assign(reg, originalReg);
    reg.past = { ...reg.past, refreshSessions: async () => {}, openDetail: async () => {} };
    const storage = new Map<string, string>();
    Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
      getItem: (key: string) => storage.get(key) ?? null,
      setItem: (key: string, value: string) => storage.set(key, value),
      removeItem: (key: string) => storage.delete(key),
    } });
    Object.defineProperty(globalThis, "window", { configurable: true, value: {
      setTimeout: () => 0, clearTimeout: () => {}, setInterval: () => 0, clearInterval: () => {},
      addEventListener: () => {}, removeEventListener: () => {},
    } });
    webLocks = fakeWebLocks();
    Object.defineProperty(globalThis, "navigator", { configurable: true, value: { onLine: true, locks: webLocks.locks } });
    forgetIntake();
    localStorage.setItem("realminute-intake", JSON.stringify({
      url: "https://intake.example", key: "synthetic-key", expiresAt: 4102444800, record: true,
    }));
    jobs = new Map(); chunks = new Map(); deletedJobs = []; deletedChunks = []; confirmCalls = []; confirmAnswer = false;
    const toasts = recordToasts();
    alerts = toasts.shown;
    const stopAnswering = answerConfirms((ask) => { confirmCalls.push(ask.description); return confirmAnswer; });
    stopWatching = () => { toasts.stop(); stopAnswering(); };
    jobs.set(KEY, saved());
    for (const seq of [0, 1]) chunks.set(`${KEY}:${seq}`, { sid: KEY, seq, blob: new Blob([new Uint8Array([seq + 1])]) });
    reply = () => Response.json({ ok: true, parts: [], bytes: 0, sealed: false });
    mock.method(outbox, "jobs", async () => [...jobs.values()].map((j) => structuredClone(j)));
    mock.method(outbox, "putJob", async (j: OutJob) => { jobs.set(j.key, structuredClone(j)); });
    mock.method(outbox, "delJob", async (key: string) => { deletedJobs.push(key); jobs.delete(key); });
    mock.method(outbox, "chunks", async (key: string) => [...chunks.values()].filter((c) => c.sid === key));
    mock.method(outbox, "chunkInventory", async (key: string) => [...chunks.values()].filter((c) => c.sid === key));
    mock.method(outbox, "delChunks", async (key: string) => {
      deletedChunks.push(key);
      for (const [id, chunk] of chunks) if (chunk.sid === key) chunks.delete(id);
    });
    mock.method(globalThis, "fetch", async (url: string) => {
      const u = new URL(url, "http://localhost");
      if (u.pathname === "/api/meetings/session") {
        if (!sessionDetail) return Response.json({ ok: false, error: "Example not found" }, { status: 404 });
        return Response.json({ ok: true, session: sessionDetail });
      }
      if (u.pathname === "/api/meetings/job") return Response.json({ ok: true, job: { stage: "review_pending" } });
      if (["/api/meetings/profile-options", "/api/meetings/projects"].includes(u.pathname)) return Response.json({ ok: true });
      if (u.pathname === "/api/meetings/sessions") {
        if (!sessionRows) return Response.json({ ok: false, error: "Example server down" }, { status: 503 });
        return Response.json({ ok: true, sessions: sessionRows, total: sessionRows.length });
      }
      return reply();
    });
  });

  afterEach(async () => {
    try {
      await finishPending?.();
    } finally {
      stopWatching();
      closeUnansweredConfirm();
      forgetIntake();
      deviceNotices.set({ items: {} });
      mock.restoreAll();
      Object.assign(reg, originalReg);
      globals.forEach((key, index) => {
        const descriptor = descriptors[index];
        if (descriptor) Object.defineProperty(globalThis, key, descriptor);
        else Reflect.deleteProperty(globalThis, key);
      });
    }
  });

  it("shows exactly one entry naming its meeting, with a way out, and nothing else repeats it", async () => {
    await recoverLast();
    await checked();
    const all = entries();
    assert.equal(all.length, 1, "one recording, one entry");
    const [n] = all;
    assert.equal(n.key, KEY);
    assert.match(n.meeting.label, /14:06/, "names the start time in the meeting's zone");
    assert.match(n.meeting.label, /Synthetic weekly sync/, "names the meeting");
    const view = noticeView(n);
    assert.ok(view.actions.length >= 1, "offers an action that resolves it");
    assert.equal(view.needsPerson, true);
    assert.doesNotMatch(view.body, /접수 기록|가져갔는지/, "no system terms");
    const f = flowStore.get();
    assert.doesNotMatch(f.stateText, /실패|확인하지 못했습니다/, "the dock status line does not repeat it");
    assert.deepEqual(statusBarModel({ ...f, isRecording: false }).messages, [], "no second copy as a warning row");
    assert.deepEqual([deletedJobs, deletedChunks, confirmCalls], [[], [], []], "nothing is deleted on a guess");
    assert.ok(jobs.has(KEY));
  });

  it("offers to open the one same-title meeting that started at the same moment, as a candidate only", async () => {
    sessionRows = [
      { session_id: "example-other", title: "Example other", recording_started_at: "2026-10-28T09:00:00+09:00", meeting_date: "2026-10-28" },
      { session_id: "example-weekly", title: "Synthetic weekly sync", recording_started_at: "2026-10-28T05:06:00Z", meeting_date: "2026-10-28", received_chunks: 2 },
    ];
    await recoverLast();
    await checked();
    const [n] = entries();
    assert.deepEqual(n.state, { kind: "cloud-lost", server: { match: "candidate", sid: "example-weekly", title: "Synthetic weekly sync" } });
    assert.deepEqual(noticeView(n).actions, ["open", "save", "discard"]);
    assert.doesNotMatch(noticeView(n).body, /모두 받았습니다/);
    await noticeAction(KEY, "discard");
    assert.match(confirmCalls[0], /이 기기에만 있을 수 있습니다/);
    const opened: string[] = [];
    reg.past = { ...reg.past, openDetail: async (sid: string) => { opened.push(sid); } } as typeof reg.past;
    await noticeAction(KEY, "open");
    assert.deepEqual(opened, ["example-weekly"]);
  });

  it("a different meeting that started 30 s later is not taken for this recording", async () => {
    sessionRows = [
      { session_id: "example-room-b", title: "Example budget review", recording_started_at: "2026-10-28T14:06:30+09:00", meeting_date: "2026-10-28", received_chunks: 9 },
    ];
    await recoverLast();
    await checked();
    const [n] = entries();
    assert.deepEqual(n.state, { kind: "cloud-lost", server: "ambiguous" });
    assert.deepEqual(noticeView(n).actions, ["save", "discard"], "no 「회의 열기」 to a meeting that may not be this one");
    assert.doesNotMatch(noticeView(n).body, /Example budget review/);
  });

  it("an untitled recording matched only by start time is never called fully received", async () => {
    jobs.set(KEY, { ...saved(), cloudStart: { ...saved().cloudStart, title: "" } });
    sessionRows = [
      { session_id: "example-room-b", title: "Example budget review", recording_started_at: "2026-10-28T14:06:30+09:00", meeting_date: "2026-10-28", received_chunks: 9 },
    ];
    await recoverLast();
    await checked();
    const [n] = entries();
    assert.doesNotMatch(noticeView(n).body, /모두 받았습니다/);
    assert.ok(noticeView(n).actions.includes("save"));
  });

  it("two meetings near the same start leave the choice to the person", async () => {
    sessionRows = [
      { session_id: "example-50s", title: "Synthetic weekly sync", recording_started_at: "2026-10-28T14:05:10+09:00", meeting_date: "2026-10-28", received_chunks: 2 },
      { session_id: "example-2s", title: "Synthetic weekly sync", recording_started_at: "2026-10-28T14:06:02+09:00", meeting_date: "2026-10-28", received_chunks: 2 },
    ];
    await recoverLast();
    await checked();
    assert.deepEqual(entries()[0].state, { kind: "cloud-lost", server: "ambiguous" });
  });

  it("a meeting the server only partly received keeps the save and does not say it has the audio", async () => {
    jobs.set(KEY, { ...saved(), sid: "example-weekly" });
    sessionDetail = { session_id: "example-weekly", title: "Synthetic weekly sync", status: "recording", received_chunks: 1 };
    await recoverLast();
    await checked();
    const [n] = entries();
    assert.deepEqual(n.state, { kind: "cloud-lost", server: { match: "session", sid: "example-weekly", title: "Synthetic weekly sync", hasEveryPiece: false } });
    const v = noticeView(n);
    assert.deepEqual(v.actions, ["open", "save", "discard"]);
    assert.doesNotMatch(v.body, /모두 받았습니다/);
    confirmAnswer = false;
    await noticeAction(KEY, "discard");
    assert.match(confirmCalls[0], /되돌릴 수 없습니다/);
  });

  const colleague = { session_id: "example-colleague", title: "Synthetic weekly sync", recording_started_at: "2026-10-28T14:05:40+09:00", meeting_date: "2026-10-28", received_chunks: 300 };
  const ONLY_HERE = /이 기기에만 있을 수 있습니다.*되돌릴 수 없습니다/;

  it("a colleague's same-title meeting 20 s earlier is only a meeting to look at, never this recording received", async () => {
    sessionRows = [colleague];
    await recoverLast();
    await checked();
    const [n] = entries();
    const v = noticeView(n);
    assert.doesNotMatch(v.body, /모두 받았습니다|지워도 됩니다/, "a candidate never says the server has the audio");
    assert.match(v.body, /이 녹음인지/, "says it may not be this recording");
    assert.deepEqual(v.actions, ["open", "save", "discard"]);
    await noticeAction(KEY, "discard");
    assert.match(confirmCalls[0], ONLY_HERE, "the confirm keeps the only-copy warning");
    assert.deepEqual([deletedJobs, chunks.size], [[], 2]);
  });

  it("a cancelled recording matched by start time is never told to delete the server meeting", async () => {
    jobs.set(KEY, saved(KEY, "discard"));
    sessionRows = [colleague];
    await recoverLast();
    await checked();
    const [n] = entries();
    const v = noticeView(n);
    assert.doesNotMatch(v.body, /열어 지우|지우세요/, "no advice to delete anything on the server");
    assert.match(v.body, /취소한 녹음/);
  });

  const sameSid = (index: Record<string, unknown>, extra: Record<string, unknown> = {}) => {
    jobs.set(KEY, { ...saved(), sid: "example-weekly" });
    sessionDetail = { session_id: "example-weekly", title: "Synthetic weekly sync", status: "stopped", received_chunks: Object.keys(index).length, chunk_index: index, chunk_index_partial: false, ...extra };
  };

  const receipts = async () => Object.fromEntries(await Promise.all([...chunks.values()].map(async (c) =>
    [String(c.seq), { len: c.blob.size, sha: await sha256Hex(c.blob) }] as const)));

  it("the same session with every piece by seq, length and hash says the server has all of this device's audio", async () => {
    sameSid(await receipts());
    await recoverLast();
    await checked();
    const [n] = entries();
    assert.match(noticeView(n).body, /모두 받았습니다/);
    await noticeAction(KEY, "discard");
    assert.match(confirmCalls[0], /그대로 둡니다/);
  });

  it("the same session counting as many pieces but holding other seqs is not fully received", async () => {
    chunks.delete(`${KEY}:1`);
    chunks.set(`${KEY}:5`, { sid: KEY, seq: 5, blob: new Blob([new Uint8Array([6])]) });
    sameSid({ "0": { len: 1, sha: "a" }, "1": { len: 1, sha: "b" } });
    await recoverLast();
    await checked();
    const [n] = entries();
    assert.doesNotMatch(noticeView(n).body, /모두 받았습니다/);
    await noticeAction(KEY, "discard");
    assert.match(confirmCalls[0], ONLY_HERE);
  });

  it("the same session with a piece of another length is not fully received", async () => {
    sameSid({ "0": { len: 1, sha: "a" }, "1": { len: 7, sha: "b" } });
    await recoverLast();
    await checked();
    assert.doesNotMatch(noticeView(entries()[0]).body, /모두 받았습니다/);
  });

  it("the same session whose receipt index is partial is not fully received", async () => {
    sameSid({ "0": { len: 1, sha: "a" }, "1": { len: 1, sha: "b" } }, { received_chunks: 3, chunk_index_partial: true });
    await recoverLast();
    await checked();
    assert.doesNotMatch(noticeView(entries()[0]).body, /모두 받았습니다/);
  });

  it("the same session holding pieces of the same length but other bytes is not fully received", async () => {
    sameSid({ "0": { len: 1, sha: "0".repeat(64) }, "1": { len: 1, sha: "1".repeat(64) } });
    await recoverLast();
    await checked();
    assert.doesNotMatch(noticeView(entries()[0]).body, /모두 받았습니다/);
    await noticeAction(KEY, "discard");
    assert.match(confirmCalls[0], ONLY_HERE);
  });

  const handedTo = (status: string, index: Record<string, unknown>, step: OutJob["step"] = "chunks") => {
    const j = saved(KEY, step);
    j.cloudStart = { ...j.cloudStart, prepared_session_id: "example-prepared" };
    jobs.set(KEY, j);
    sessionDetail = { session_id: "example-prepared", title: "Synthetic weekly sync", status, owner: "example-colleague",
      received_chunks: Object.keys(index).length, chunk_index: index, chunk_index_partial: false };
  };

  it("the meeting this device prepared, now holding someone else's audio, is only a meeting to look at", async () => {
    handedTo("recording", { "0": { len: 1, sha: "0".repeat(64) }, "1": { len: 1, sha: "1".repeat(64) } });
    await recoverLast();
    await checked();
    const [n] = entries();
    assert.deepEqual(n.state, { kind: "cloud-lost", server: { match: "candidate", sid: "example-prepared", title: "Synthetic weekly sync" } });
    const v = noticeView(n);
    assert.doesNotMatch(v.body, /모두 받았습니다|지워도 됩니다/);
    assert.match(v.body, /이 녹음인지/);
    await noticeAction(KEY, "discard");
    assert.match(confirmCalls[0], ONLY_HERE);
  });

  it("the meeting this device prepared, holding every piece of this device's audio, is this recording received", async () => {
    handedTo("stopped", await receipts());
    await recoverLast();
    await checked();
    const [n] = entries();
    assert.deepEqual(n.state, { kind: "cloud-lost", server: { match: "session", sid: "example-prepared", title: "Synthetic weekly sync", hasEveryPiece: true } });
  });

  it("a cancelled recording never advises anything on the meeting server, even when its prepared meeting is a colleague's", async () => {
    handedTo("stopped", {}, "discard");
    await recoverLast();
    await checked();
    const [n] = entries();
    const v = noticeView(n);
    assert.match(v.body, /취소한 녹음/);
    assert.doesNotMatch(v.body, /회의를 열어|지우고|지우세요|회의 목록/, "no advice about the server meeting");
    assert.deepEqual(v.actions, ["save", "discard"], "no 「회의 열기」 to a meeting this recording never had");
    await noticeAction(KEY, "discard");
    assert.match(confirmCalls[0], /되돌릴 수 없습니다/);
  });

  for (const [why, setup] of [
    ["a full page of other meetings", () => {
      sessionRows = Array.from({ length: 200 }, (_, i) => ({ session_id: `example-${i}`, title: "Example other",
        recording_started_at: "2026-10-29T10:00:00+09:00", meeting_date: "2026-10-29" }));
    }],
    ["no start time on this device", () => {
      jobs.set(KEY, { ...saved(), cloudStart: { ...saved().cloudStart, recording_started_at: "" } });
    }],
  ] as const) {
    it(`a server that answered but cannot tell (${why}) does not blame the connection or offer a recheck`, async () => {
      setup();
      await recoverLast();
      await checked();
      const v = noticeView(entries()[0]);
      assert.doesNotMatch(v.body, /연결/);
      assert.deepEqual(v.actions, ["save", "discard"]);
    });
  }

  for (const [why, status, line] of [
    ["is logged out", 401, /로그인/],
    ["fails", 503, /서버가 지금 답하지 못해/],
  ] as const) {
    it(`a lookup the server ${why} on says so plainly and offers a recheck`, async () => {
      mock.method(globalThis, "fetch", async (url: string) => {
        const u = new URL(url, "http://localhost");
        if (u.pathname.startsWith("/api/meetings/session")) return Response.json({ ok: false, error: "Example refusal" }, { status });
        return reply();
      });
      await recoverLast();
      await checked();
      const v = noticeView(entries()[0]);
      assert.match(v.body, line);
      assert.doesNotMatch(v.body, /연결되면/);
      assert.deepEqual(v.actions, ["recheck", "save", "discard"]);
    });
  }

  it("a lookup that never reaches the server says to recheck once connected", async () => {
    mock.method(globalThis, "fetch", async (url: string) => {
      const u = new URL(url, "http://localhost");
      if (u.pathname.startsWith("/api/meetings/session")) throw new TypeError("Example network down");
      return reply();
    });
    await recoverLast();
    await checked();
    const v = noticeView(entries()[0]);
    assert.match(v.body, /연결되면/);
    assert.deepEqual(v.actions, ["recheck", "save", "discard"]);
  });

  it("another window sending this recording blocks the delete, and a free lock lets it through", async () => {
    const { elsewhere } = webLocks;
    await recoverLast();
    await checked();
    elsewhere.add(`enp-outbox:${KEY}`);
    confirmAnswer = true;
    await noticeAction(KEY, "discard");
    assert.deepEqual([deletedJobs, chunks.size], [[], 2], "nothing is deleted while another window holds it");
    assert.equal(alerts.length, 1);
    assert.equal(alerts[0].tone, "warn");
    assert.match(alerts[0].text, /다른 창.*보내는 중.*그 창을 닫으면/);
    elsewhere.clear();
    await noticeAction(KEY, "discard");
    assert.deepEqual(deletedJobs, [KEY]);
    assert.equal(chunks.size, 0);
  });

  for (const [how, resend] of [
    ["from 「다시 보내기」", () => noticeAction(KEY, "retry")],
    ["from a reload", () => recoverLast()],
  ] as const) {
    it(`deleting the device copy while that recording is being sent again ${how} deletes nothing and says why`, async () => {
      jobs.set(KEY, { ...saved(KEY), cloudSealed: false });
      (globalThis as { window: { setTimeout: unknown } }).window.setTimeout = (fn: () => void, ms: number) => (ms >= 30000 ? 0 : setTimeout(fn, 0));
      let hang = false;
      let release!: (response: Response) => void;
      const blocked = new Promise<Response>((resolve) => { release = resolve; });
      mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
        const u = new URL(url, "http://localhost");
        const m = (init?.method ?? "GET").toUpperCase();
        if (hang && u.hostname === "intake.example") return blocked;
        if (u.hostname === "intake.example" && m === "GET") return Response.json({ ok: true, parts: [], bytes: 0, sealed: false });
        if (u.hostname === "intake.example" && m === "POST") return Response.json({ ok: true });
        if (u.hostname === "intake.example") return Response.json({ ok: false, error: "Example part refused", block: "example-refused" }, { status: 409 });
        return Response.json({ ok: true, sessions: [] });
      });
      await recoverLast();
      for (let i = 0; i < 400 && entries()[0]?.state.kind !== "halted"; i++) await new Promise((r) => setTimeout(r, 0));
      assert.ok(noticeView(entries()[0]).actions.includes("discard"));
      hang = true;
      const sending = resend();
      void sending.catch(() => {});
      finishPending = async () => {
        release(Response.json({ ok: false, error: "Example request refused" }, { status: 409 }));
        await sending;
      };
      await new Promise((r) => setTimeout(r, 0));
      confirmAnswer = true;
      await noticeAction(KEY, "discard");
      assert.deepEqual([deletedJobs, chunks.size], [[], 2], "nothing is deleted while it is being sent");
      assert.ok(jobs.has(KEY));
      assert.equal(alerts.length, 1, "the person is told why");
      assert.equal(alerts[0].tone, "warn");
      assert.match(alerts[0].text, /보내는 중/);
    });
  }

  it("a cloud recording whose pieces the cloud refuses keeps one way out per recording, front or back", async () => {
    const bg = "demo-lost-bg";
    for (const k of [KEY, bg]) {
      jobs.set(k, { ...saved(k), cloudSealed: false, updatedAt: k === KEY ? 1 : 2 });
      for (const seq of [0, 1]) chunks.set(`${k}:${seq}`, { sid: k, seq, blob: new Blob([new Uint8Array([seq + 1])]) });
    }
    (globalThis as { window: { setTimeout: unknown } }).window.setTimeout = (fn: () => void, ms: number) => (ms >= 30000 ? 0 : setTimeout(fn, 0));
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const u = new URL(url, "http://localhost");
      const m = (init?.method ?? "GET").toUpperCase();
      if (u.hostname === "intake.example" && m === "GET") return Response.json({ ok: true, parts: [], bytes: 0, sealed: false });
      if (u.hostname === "intake.example" && m === "POST") return Response.json({ ok: true });
      if (u.hostname === "intake.example") return Response.json({ ok: false, error: "Example part refused", block: "example-refused" }, { status: 409 });
      return Response.json({ ok: true, sessions: [] });
    });
    await recoverLast();
    for (let i = 0; i < 400 && entries().filter((n) => n.state.kind === "halted").length < 2; i++) await new Promise((r) => setTimeout(r, 0));
    for (const k of [KEY, bg]) {
      const n = deviceNotices.get().items[k];
      assert.equal(n?.state.kind, "halted", k);
      assert.deepEqual(noticeView(n).actions, ["retry", "save", "discard"], k);
    }
    assert.deepEqual([...jobs.keys()].sort(), [KEY, bg].sort(), "both recordings stay on the device");
    assert.equal(chunks.size, 4);
    assert.equal(flowStore.get().held?.key, KEY, "the front recording still holds the dock until the person resolves it");
    assert.doesNotMatch(flowStore.get().stateText, /받지 않았습니다/, "the status line does not repeat the entry");
    confirmAnswer = true;
    await noticeAction(KEY, "discard");
    assert.equal(flowStore.get().held, null, "deleting it knowingly frees 「+ 새 회의」");
  });

  it("says plainly when the server has no such meeting, and offers the audio as a file", async () => {
    await recoverLast();
    await checked();
    const [n] = entries();
    assert.deepEqual(n.state, { kind: "cloud-lost", server: "absent" });
    assert.equal(n.wholeAudio, "chunks");
    assert.deepEqual(noticeView(n).actions, ["save", "discard"]);
  });

  it("still offers the audio as a file when the device cannot list its stored pieces", async () => {
    mock.method(outbox, "chunkInventory", async () => undefined);
    await recoverLast();
    await checked();
    const [n] = entries();
    assert.deepEqual(n.state, { kind: "cloud-lost", server: "absent" });
    assert.deepEqual(noticeView(n).actions, ["save", "discard"]);
  });

  it("keeps checking open while the server cannot answer", async () => {
    sessionRows = null;
    await recoverLast();
    await checked();
    const [n] = entries();
    assert.deepEqual(n.state, { kind: "cloud-lost", server: "server-busy" });
    assert.deepEqual(noticeView(n).actions, ["recheck", "save", "discard"]);
  });

  for (const [online, server] of [[true, "no-answer"], [false, "offline"]] as const) {
    it(`a lookup the server never answers ends in 「다시 확인」 after 15 s, blaming the connection only when offline (${online})`, async () => {
      (globalThis as { navigator: { onLine: boolean } }).navigator.onLine = online;
      (globalThis as { window: { setTimeout: unknown } }).window.setTimeout = (fn: () => void, ms: number) => (ms === 15000 ? setTimeout(fn, 1) : 0);
      let reached = 0;
      mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
        const u = new URL(url, "http://localhost");
        if (u.pathname === "/api/meetings/sessions") {
          reached++;
          return new Promise<Response>((_, reject) => init?.signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError"))));
        }
        return reply();
      });
      await recoverLast();
      for (let i = 0; i < 200 && entries()[0]?.state.kind === "cloud-lost" && (entries()[0].state as { server: unknown }).server === "checking"; i++) {
        await new Promise((r) => setTimeout(r, 1));
      }
      const [n] = entries();
      assert.equal(reached, 1);
      assert.deepEqual(n.state, { kind: "cloud-lost", server });
      const v = noticeView(n);
      if (online) {
        assert.equal(v.body, "서버의 답을 받지 못해 이 녹음이 들어갔는지 확인하지 못했습니다. 잠시 뒤 「다시 확인」을 누르세요. 음성은 이 기기에 있습니다.");
      }
      assert.deepEqual(v.actions, ["recheck", "save", "discard"]);
    });
  }

  for (const step of ["chunks", "discard"] as const) {
    it(`a recording whose tab died before counting its stored pieces (${step}) still offers them as a file`, async () => {
      jobs.set(KEY, { ...saved(KEY, step), produced: 0 });
      await recoverLast();
      await checked();
      const [n] = entries();
      assert.ok(noticeView(n).actions.includes("save"), noticeView(n).actions.join());
      const file = await noticeAudio(KEY);
      assert.equal(file?.size, 2);
    });

    it(`a recording with nothing stored on this device (${step}) offers no save that would do nothing`, async () => {
      jobs.set(KEY, saved(KEY, step));
      chunks.clear();
      await recoverLast();
      await checked();
      const [n] = entries();
      assert.ok(!noticeView(n).actions.includes("save"), noticeView(n).actions.join());
      assert.equal(await noticeAudio(KEY), null);
    });
  }

  it("two lost recordings, one cancelled, are two entries and the cancelled one says so", async () => {
    jobs.set("demo-lost-cancelled", saved("demo-lost-cancelled", "discard"));
    chunks.set("demo-lost-cancelled:0", { sid: "demo-lost-cancelled", seq: 0, blob: new Blob([new Uint8Array([9])]) });
    await recoverLast();
    await checked();
    const all = entries();
    assert.equal(all.length, 2);
    const cancelled = all.find((x) => x.key === "demo-lost-cancelled")!;
    assert.equal(cancelled.what, "취소한 녹음");
    assert.deepEqual(noticeView(cancelled).actions, ["save", "discard"]);
    assert.match(noticeView(cancelled).body, /취소한 녹음/);
  });

  it("removes the local copy only after the person confirms, and the entry goes with it", async () => {
    await recoverLast();
    await checked();
    await noticeAction(KEY, "discard");
    assert.equal(confirmCalls.length, 1);
    assert.match(confirmCalls[0], /Synthetic weekly sync/, "the confirm names the meeting");
    assert.deepEqual([deletedJobs, chunks.size], [[], 2], "declining keeps everything");
    assert.equal(entries().length, 1);
    confirmAnswer = true;
    await noticeAction(KEY, "discard");
    assert.equal(confirmCalls.length, 2);
    assert.deepEqual(deletedJobs, [KEY]);
    assert.equal(chunks.size, 0);
    assert.deepEqual(entries(), []);
    assert.equal(flowStore.get().held, null, "nothing holds the dock for a recording that is gone");
  });

  it("a recording waiting for the server keeps its entry when the next meeting takes the dock", async () => {
    reply = () => Response.json({ ok: true, parts: [], bytes: 8, sealed: true, done: false });
    let releaseRetry!: () => void;
    const retry = new Promise<void>((resolve) => { releaseRetry = resolve; });
    let retryScheduled = false;
    mock.method(window, "setTimeout", (fn: () => void, ms: number) => {
      if (ms >= 1000) {
        retryScheduled = true;
        void retry.then(fn);
      }
      return 0;
    });
    Object.defineProperty(globalThis, "document", { configurable: true,
      value: { hidden: false, addEventListener: () => {}, removeEventListener: () => {} } });
    const sending = recoverLast();
    void sending.catch(() => {});
    let adopted: Promise<void> | undefined;
    finishPending = async () => {
      reply = () => Response.json({ ok: true, parts: [], bytes: 8, sealed: true, done: true });
      releaseRetry();
      for (const result of await Promise.allSettled([sending, adopted])) {
        if (result.status === "rejected") throw result.reason;
      }
    };
    for (let i = 0; i < 50 && (!retryScheduled || entries()[0]?.state.kind !== "cloud-wait"); i++) {
      await new Promise((r) => setImmediate(r));
    }
    assert.equal(entries()[0]?.state.kind, "cloud-wait");
    assert.equal(retryScheduled, true, "the server answered that the handoff is still pending");
    adoptJob("example-next-meeting", "example-next-job", false);
    adopted = pollJob("example-next-job");
    void adopted.catch(() => {});
    assert.equal(entries()[0]?.state.kind, "cloud-wait", "not overwritten with 「뒤에서 보내는 중」");
  });

  it("a server-confirmed done item still drops silently", async () => {
    reply = () => Response.json({ ok: true, parts: [], bytes: 0, sealed: true, done: true, session_id: "20261026_140605_회의" });
    await recoverLast();
    await checked();
    assert.deepEqual(entries().filter((x) => x.state.kind !== "done"), []);
    assert.deepEqual(deletedJobs, [KEY]);
  });
});
