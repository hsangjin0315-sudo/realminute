import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { liveStore } from "../../lib/live.ts";
import { outbox, type OutChunk, type OutJob } from "../../lib/outbox.ts";
import { storeJobsIn } from "../../lib/outbox-fake.ts";
import { config } from "../../lib/config.ts";
import { MeetingServer } from "../../../tests/meeting-server.ts";
import { forgetIntake } from "../../lib/intake.ts";
import { session, setPageAccount } from "../../lib/csrf.ts";
import type { ConfirmAsk } from "../../lib/confirm.ts";
import { MEETING_PURPOSE_OPTIONS } from "../../lib/meeting-purpose.ts";
import { answerConfirms } from "../../lib/confirm-fake.ts";
import { reg } from "../../registry.ts";
import { noteInfoServers } from "../note/info-sync-fake.ts";
import { bindNote, setNoteInfo, bindLocal, flushLocalNote, flushNoteOnHide, noteHoldsSignOut, noteMemo, noteStore, noteUnsaved } from "../note/note-store.ts";
import { clearLocalNote, closeRecordingNote, importLegacyDraft, leftNotes, localNoteStore, readLocalNote, takeLeftNote, writeLocalNote, EMPTY_LOCAL_INFO } from "../note/local-note.ts";
import { dockShown, localNoteBanner, viewOf } from "../note/device.ts";
import { recordingGate } from "../../lib/offline-shell.ts";
import { ensurePrepared } from "./prepared.ts";
import { openLanding, openLocal, pastStore } from "../past/past-store.ts";
import { fakeWebLocks } from "./fake-web-locks.ts";
import { flowStore } from "./flow-store.ts";
import { deviceNotices, temporaryAccount } from "./device-notices.ts";
import { answerClaim, attachStore, cancelRecording, onAttachmentsChosen, closeState, forgetOpenMeeting, giveUpStartedUpload, logoutBlocked, newMeeting, onFileChosen, recoverLast, resumeDeviceJobs, reviewLeftNote, startedUploadUndelivered, startRecording, stopRecording, uploadAndMake } from "./flow.ts";
import { eraseAccountRecord } from "../../lib/account-record.ts";
import { asProductPage } from "../../lib/product-page.ts";

const globals = ["window", "navigator", "localStorage", "document", "MediaRecorder", "HTMLTextAreaElement", "HTMLInputElement"] as const;
const descriptors = globals.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));
const initialFlow = structuredClone(flowStore.get());
const originalReg = { ...reg };
const MEMO_QUESTION = "이 메모를 이번 녹음에 담을까요?";
const tick = () => new Promise((r) => setTimeout(r, 5));
async function until(fn: () => boolean) {
  for (let i = 0; i < 200 && !fn(); i++) await tick();
  assert.ok(fn(), "timed out");
}

class FakeRecorder {
  static last: FakeRecorder | null = null;
  constructor() { FakeRecorder.last = this; }
  state = "recording";
  ondataavailable: ((evt: { data: Blob }) => void) | null = null;
  onstop: (() => void) | null = null;
  onerror: (() => void) | null = null;
  start() { setTimeout(() => this.ondataavailable?.({ data: new Blob([AUDIO]) }), 0); }
  requestData() {}
  stop() { this.state = "inactive"; this.onstop?.(); }
}

let jobs: Map<string, OutJob>;
let chunks: Map<string, OutChunk>;
let posts: { path: string; body: Record<string, any> | null }[];
let online: boolean;
let storeFails: boolean;
let pending: Promise<unknown>[];

const readStored = { jobs: outbox.jobs, others: outbox.others };
const AUDIO = "synthetic chunk";
const receipts = { 0: { len: AUDIO.length, sha: createHash("sha256").update(AUDIO).digest("hex") } };
const prepares = () => posts.filter((p) => p.path.endsWith("/start") && p.body?.prepare);
const sidOf = (key: string) => `meeting-of-${key}`;
const titlesSentTo = (sid: string) => posts.filter((p) => p.path.endsWith("/memo") && p.body?.session_id === sid)
  .map((p) => p.body?.info_cas?.title?.value).filter(Boolean);

async function recordOffline() {
  const before = new Set(jobs.keys());
  await startRecording();
  assert.equal(flowStore.get().isRecording, true);
  const key = [...jobs.keys()].find((k) => !before.has(k))!;
  await until(() => [...chunks.values()].some((c) => c.sid === key));
  return key;
}

async function stopOffline(key: string) {
  pending.push(stopRecording());
  await until(() => jobs.get(key)?.step === "chunks");
}

async function typeTitle(title: string) {
  await bindLocal();
  setNoteInfo({ title });
  flushLocalNote();
}

async function reconnect() {
  online = true;
  liveStore.set({ link: "up" });
  await until(() => jobs.size === 0);
}

describe("a note written around an offline recording stays with that recording", () => {
  let stopAnswering: () => void;
  beforeEach(() => {
    flowStore.set(structuredClone(initialFlow));
    deviceNotices.set({ items: {}, leftNotes: [] });
    attachStore.set({ items: [] });
    clearLocalNote();
    online = false; storeFails = false; pending = [];
    session().userId = "";
    config.userEmail = ""; asProductPage(false);
    config.deviceOffline = false;
    temporaryAccount.set({ id: "" });
    const info = noteInfoServers();
    jobs = new Map(); chunks = new Map(); posts = [];
    const storage = new Map([["realminute:device-recording-principal", "a".repeat(64)]]);
    const timers = { setTimeout: (fn: () => void, ms: number) => setTimeout(fn, ms >= 5000 ? 50 : 0), clearTimeout, setInterval: () => 0, clearInterval, addEventListener: () => {}, removeEventListener: () => {} };
    const locks = fakeWebLocks().locks;
    const values: Record<string, unknown> = {
      window: timers,
      navigator: { get onLine() { return online; }, locks, mediaDevices: { getUserMedia: async () => ({ getTracks: () => [], getAudioTracks: () => [] }) } },
      localStorage: { getItem: (k: string) => storage.get(k) ?? null, setItem: (k: string, v: string) => { storage.set(k, v); }, removeItem: (k: string) => { storage.delete(k); }, get length() { return storage.size; }, key: (i: number) => [...storage.keys()][i] ?? null },
      document: { activeElement: null, addEventListener: () => {}, removeEventListener: () => {} },
      MediaRecorder: FakeRecorder,
      HTMLTextAreaElement: class {},
      HTMLInputElement: class {},
    };
    for (const [key, value] of Object.entries(values)) Object.defineProperty(globalThis, key, { configurable: true, value });
    Object.assign(reg, originalReg);
    reg.past = { ...reg.past, refreshSessions: async () => {}, openDetail: async () => {}, openLocal: async () => {}, showsLocal: () => true };
    liveStore.set({ link: "down" });
    stopAnswering = answerConfirms(() => true);
    mock.method(outbox, "putChunk", async (c: OutChunk) => { if (storeFails) return undefined; chunks.set(`${c.sid}:${c.seq}`, c); return [c.sid, c.seq]; });
    mock.method(outbox, "putRecordingChunk", async (c: OutChunk, j: OutJob) => {
      if (storeFails) return false;
      chunks.set(`${c.sid}:${c.seq}`, c);
      jobs.set(j.key, structuredClone(j));
      return true;
    });
    const of = (key: string) => [...chunks.values()].filter((c) => c.sid === key);
    mock.method(outbox, "chunks", async (key: string) => of(key));
    mock.method(outbox, "chunkInventory", async (key: string) => of(key));
    mock.method(outbox, "delChunks", async (key: string) => { for (const [k, c] of chunks) if (c.sid === key) chunks.delete(k); });
    mock.method(outbox, "putJob", async (j: OutJob) => { jobs.set(j.key, structuredClone(j)); return j.key; });
    mock.method(outbox, "delJob", async (key: string) => { jobs.delete(key); });
    mock.method(outbox, "ok", async () => true);
    mock.method(outbox, "empty", async () => jobs.size === 0);
    mock.method(outbox, "jobs", async () => [...jobs.values()]);
    mock.method(outbox, "clearRecording", async (key: string) => {
      jobs.delete(key);
      for (const [k, c] of chunks) if (c.sid === key) chunks.delete(k);
      return true;
    });
    mock.method(outbox, "updateJob", async (key: string, change: (j: OutJob) => void | false) => {
      const job = jobs.get(key);
      if (!job) return { kind: "missing" };
      change(job);
      return { kind: "updated", job };
    });
    mock.method(outbox, "readJob", async (key: string) => jobs.has(key) ? { kind: "updated", job: jobs.get(key) } : { kind: "missing" });
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      if (!online) throw new TypeError("offline");
      const u = new URL(url, "http://localhost");
      const body = typeof init?.body === "string" ? JSON.parse(init.body) : null;
      posts.push({ path: u.pathname, body });
      if (u.pathname.endsWith("/start")) return Response.json({ ok: true, session_id: body.device_recording_key ? sidOf(body.device_recording_key) : "prepared-extra" });
      if (u.pathname.endsWith("/session")) return Response.json({ ok: true, session: { session_id: u.searchParams.get("id"), status: "recording", note_revision: "r1" }, receipts, complete: true });
      if (u.pathname.endsWith("/inputs")) return Response.json({ ok: true, ...info.inputs(u.searchParams.get("session_id")!) });
      if (u.pathname.endsWith("/memo")) return Response.json({ ok: true, results: [], memo_lines: [], ...info.memo(body) });
      if (u.pathname.endsWith("/upload")) return Response.json({ ok: true, session_id: "uploaded-file" });
      if (u.pathname.endsWith("/transcribe")) return Response.json({ ok: true, done: true });
      return Response.json({ ok: true });
    });
  });
  afterEach(async () => {
    setPageAccount("confirmed");
    session().userId = "";
    config.userEmail = ""; asProductPage(false);
    config.deviceOffline = false;
    if (flowStore.get().isRecording) pending.push(stopRecording());
    online = true;
    await Promise.race([Promise.allSettled(pending), new Promise((r) => setTimeout(r, 1000))]);
    stopAnswering();
    openLanding();
    try { await bindNote(null, []); } catch {}
    clearLocalNote();
    mock.restoreAll();
    Object.assign(reg, originalReg);
    globals.forEach((key, index) => {
      const descriptor = descriptors[index];
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else Reflect.deleteProperty(globalThis, key);
    });
  });

  it("leaves no separate note behind once the recording is uploaded", async () => {
    const key = await recordOffline();
    await stopOffline(key);
    assert.equal(readLocalNote()?.owner, key, "the room stays tied to the kept recording");
    await reconnect();
    await until(() => !localNoteStore.get().active);
    assert.deepEqual(prepares(), []);
  });

  function fillDevice(): () => void {
    const setItem = localStorage.setItem;
    localStorage.setItem = () => { throw new Error("Synthetic quota"); };
    return () => { localStorage.setItem = setItem; };
  }

  it("holds a sign-out while the device cannot keep the note, and lets it go once it can", async () => {
    await stopOffline(await recordOffline());
    const free = fillDevice();
    await typeTitle("typed on a full device");
    assert.equal(noteHoldsSignOut(false), true, "with the server down");
    assert.equal(noteHoldsSignOut(true), true, "with the server up");
    free();
    assert.equal(noteHoldsSignOut(false), false);
    const onDevice = Array.from({ length: localStorage.length }, (_, i) => localStorage.getItem(localStorage.key(i)!)).join();
    assert.match(onDevice, /typed on a full device/);
  });

  it("lets a sign-out go on when the note the device could not keep is blank", async () => {
    const free = fillDevice();
    await typeTitle("");
    assert.equal(noteHoldsSignOut(false), false);
    free();
  });

  it("offers no separate upload while the note waits for its recording", () => {
    const banner = (owned: boolean) => localNoteBanner({ link: "up", phase: "preparing", sending: false, blocking: null, waitsForRecording: owned });
    assert.equal(banner(true).upload, false);
    assert.equal(banner(false).upload, true);
  });

  it("moves what was typed after stopping into the uploaded meeting", async () => {
    const key = await recordOffline();
    await stopOffline(key);
    await typeTitle("synthetic title");
    await reconnect();
    await until(() => titlesSentTo(sidOf(key)).length > 0);
    assert.deepEqual(titlesSentTo(sidOf(key)), ["synthetic title"]);
    assert.equal(localNoteStore.get().active, false);
  });

  it("does not carry the kept recording's note into a new meeting", async () => {
    const key = await recordOffline();
    await stopOffline(key);
    await typeTitle("synthetic title");
    flowStore.set({ held: null });
    liveStore.set({ link: "up" });
    online = true;
    await newMeeting();
    assert.equal(prepares()[0]?.body?.title, undefined);
  });

  it("gives a later recording's note to that recording, not to the earlier one", async () => {
    const first = await recordOffline();
    await stopOffline(first);
    const second = await recordOffline();
    assert.equal(readLocalNote()?.owner, second);
    await typeTitle("second title");
    online = true;
    liveStore.set({ link: "up" });
    await until(() => !jobs.has(first));
    await until(() => titlesSentTo(sidOf(second)).length > 0);
    assert.deepEqual(titlesSentTo(sidOf(first)), []);
  });

  it("keeps the typed words when a later recording fails to start", async () => {
    const first = await recordOffline();
    await stopOffline(first);
    await typeTitle("typed after stopping");
    mock.method(outbox, "putJob", async () => undefined);
    await startRecording();
    assert.equal(flowStore.get().isRecording, false);
    mock.method(outbox, "putJob", async (j: OutJob) => { jobs.set(j.key, structuredClone(j)); return j.key; });
    await reconnect();
    assert.equal(readLocalNote()?.info.title, "typed after stopping");
  });

  it("keeps a repeated meeting's details out of the waiting note", async () => {
    const key = await recordOffline();
    await stopOffline(key);
    flowStore.set({ held: null });
    await newMeeting({ venue: "synthetic room" } as Parameters<typeof newMeeting>[0]);
    assert.equal(readLocalNote()?.owner, key);
    assert.equal(readLocalNote()?.info.venue, "");
  });

  async function signInAs(user: string) {
    await bindNote(null, []);
    session().userId = user;
    await bindLocal();
  }

  it("never puts another account's words into the recorder's meeting", async () => {
    await signInAs("local:a");
    const key = await recordOffline();
    await stopOffline(key);
    await signInAs("local:b");
    assert.equal(readLocalNote()?.owner, undefined, "the second account may upload its own note");
    await typeTitle("words of the second account");
    await signInAs("local:a");
    await reconnect();
    assert.deepEqual(titlesSentTo(sidOf(key)), []);
    await signInAs("local:b");
    assert.equal(readLocalNote()?.info.title, "words of the second account");
  });

  async function openPageAs(email: string, principal: string) {
    await bindNote(null, []);
    config.userEmail = email;
    localStorage.setItem("realminute:device-recording-principal", principal.repeat(64));
    await bindLocal();
  }

  for (const [host, product, email] of [
    ["names accounts only by e-mail", true, true],
    ["names nobody on the page", true, false],
    ["names nobody on the page and is not a team server", false, false],
  ] as const) {
    it(`keeps another account's words out of the recorder's meeting when the host ${host}`, async () => {
      asProductPage(product);
      const as = (who: string) => openPageAs(email ? `${who}@example.com` : "", who);
      await as("a");
      const key = await recordOffline();
      await stopOffline(key);
      await as("b");
      assert.equal(readLocalNote()?.owner, undefined);
      await typeTitle("words of the second account");
      await as("a");
      await reconnect();
      assert.deepEqual(titlesSentTo(sidOf(key)), []);
      await as("b");
      assert.equal(readLocalNote()?.info.title, "words of the second account");
    });
  }

  it("does not hand an unowned draft to a recording that is still uploading", async () => {
    asProductPage(true);
    await openPageAs("a@example.com", "a");
    const key = await recordOffline();
    await stopOffline(key);
    clearLocalNote();
    writeLocalNote({ info: { ...EMPTY_LOCAL_INFO, title: "nobody's draft" }, blocks: [], sent: null });
    await reconnect();
    assert.deepEqual(titlesSentTo(sidOf(key)), []);
    assert.equal(readLocalNote()?.info.title, "nobody's draft");
  });

  for (const [host, product, email] of [
    ["names accounts by e-mail", true, true],
    ["names nobody on the page and is not a team server", false, false],
  ] as const) {
    it(`keeps a recording's memo through a sign-out and the page closing for its own account only when the host ${host}`, async () => {
      asProductPage(product);
      const as = (who: string) => openPageAs(email ? `${who}@example.com` : "", who);
      const memo = () => readLocalNote()?.blocks.map((b) => b.text).join("") ?? "";
      await as("a");
      const key = await recordOffline();
      await stopOffline(key);
      await bindLocal();
      noteMemo.updateText(noteStore.get().blocks[0].id, "memo of the first account");
      flushLocalNote();

      eraseAccountRecord();
      assert.equal((await import("../presence/account-text.ts")).keepAccountText(), true);
      flushLocalNote();
      flushNoteOnHide();

      await as("b");
      assert.equal(memo(), "");
      assert.doesNotMatch(JSON.stringify(leftNotes(new Set())), /first account/);
      await as("a");
      assert.equal(memo(), "memo of the first account");
    });
  }

  async function signOutOffline() {
    await bindNote(null, []);
    asProductPage(true);
    config.deviceOffline = true;
    config.userEmail = "";
    localStorage.removeItem("realminute:device-recording-principal");
    localStorage.removeItem("realminute:device-recording-user");
    temporaryAccount.set({ id: "a@example.com" });
  }

  async function interruptedTemporary(title: string) {
    await signOutOffline();
    const key = await recordOffline();
    await typeTitle(title);
    const saved = structuredClone(jobs.get(key)!);
    const audio = structuredClone([...chunks]);
    const words = localStorage.getItem(`ax-meetings-local-note:temp:${key}`);
    assert.ok(words, "the words are kept with their recording");
    pending.push(stopRecording());
    await until(() => !flowStore.get().isRecording && jobs.get(key)?.step === "chunks");
    await tick();
    jobs.set(key, saved);
    for (const [k, c] of audio) chunks.set(k, c);
    localStorage.setItem(`ax-meetings-local-note:temp:${key}`, words);
    await bindNote(null, []);
    return key;
  }

  async function signInAndClaim(key: string, mine = true) {
    config.deviceOffline = false;
    await openPageAs("a@example.com", "a");
    mock.method(outbox, "others", async () => [...jobs.values()].filter((j) => j.devicePrincipal?.startsWith("temp:")));
    online = true;
    liveStore.set({ link: "up" });
    await answerClaim(key, mine);
  }
  const stops = () => posts.filter((p) => p.path.endsWith("/stop"));

  it("sends what was typed during an interrupted temporary recording once it is claimed", async () => {
    const key = await interruptedTemporary("typed while recording");
    await openPageAs("a@example.com", "a");
    writeLocalNote({ info: { ...EMPTY_LOCAL_INFO, title: "an unrelated draft" }, blocks: [], sent: null });
    await signInAndClaim(key);
    await until(() => stops().length > 0);
    assert.deepEqual(stops().map((p) => p.body?.title), ["typed while recording"]);
    assert.deepEqual(deviceNotices.get().leftNotes, [], "nothing is left to ask about");
    assert.deepEqual(titlesSentTo(sidOf(key)), []);
    assert.equal(readLocalNote()?.info.title, "an unrelated draft");
    await until(() => !jobs.has(key));
    assert.equal(localStorage.getItem(`ax-meetings-local-note:temp:${key}`), null);
    assert.deepEqual(leftNotes(new Set()), [], "the words went with the recording, not to both places");
  });

  it("does not mix what the next person types into an interrupted temporary recording", async () => {
    const key = await interruptedTemporary("typed while recording");
    await typeTitle("typed by whoever came next");
    await signInAndClaim(key);
    await until(() => stops().length > 0);
    assert.deepEqual(stops().map((p) => p.body?.title), ["typed while recording"]);
    assert.equal(leftNotes(new Set())[0]?.note.info.title, "typed by whoever came next");
  });

  it("keeps the words when the person says the temporary recording is not theirs", async () => {
    const key = await interruptedTemporary("typed while recording");
    await signInAndClaim(key, false);
    assert.equal(stops().length, 0);
    assert.equal(readLocalNote(), null);
    const [left] = deviceNotices.get().leftNotes;
    assert.equal(left?.takeable, true);
    await reviewLeftNote(left.at);
    assert.equal(readLocalNote()?.info.title, "typed while recording");
  });

  it("returns the words to the signed-out note when a temporary recording is cancelled", async () => {
    await signOutOffline();
    const key = await recordOffline();
    await typeTitle("kept words");
    pending.push(cancelRecording());
    await until(() => !jobs.has(key));
    assert.equal(readLocalNote()?.info.title, "kept words");
    assert.equal(localStorage.getItem(`ax-meetings-local-note:temp:${key}`), null);
  });

  it("keeps the recording bar on screen after a temporary recording is finished", async () => {
    await signOutOffline();
    await stopOffline(await recordOffline());
    await until(() => flowStore.get().stateText.startsWith("임시 녹음을 이 기기에 보관했습니다"));
    assert.equal(dockShown(reg.flow!.device(), { kind: "local" }), true);
  });

  it("shows words written while signed out and takes them only when asked", async () => {
    asProductPage(true);
    writeLocalNote({ info: { ...EMPTY_LOCAL_INFO, title: "signed out words" }, blocks: [], sent: null });
    await openPageAs("a@example.com", "a");
    assert.equal(readLocalNote(), null);
    assert.equal(leftNotes(new Set())[0]?.note.info.title, "signed out words");
    writeLocalNote({ info: { ...EMPTY_LOCAL_INFO, title: "own draft" }, blocks: [], sent: null });
    assert.equal(takeLeftNote("ax-meetings-local-note"), false, "never over the person's own words");
    assert.equal(readLocalNote()?.info.title, "own draft");
    clearLocalNote();
    assert.equal(takeLeftNote("ax-meetings-local-note"), true);
    assert.equal(readLocalNote()?.info.title, "signed out words");
    assert.deepEqual(leftNotes(new Set()), []);
  });

  it("puts signed-out words on the open note only after the person reads and accepts them", async () => {
    asProductPage(true);
    writeLocalNote({ info: { ...EMPTY_LOCAL_INFO, title: "signed out words" }, blocks: [], sent: null });
    await openPageAs("a@example.com", "a");
    let accept = false;
    let shown = "";
    stopAnswering();
    stopAnswering = answerConfirms((ask) => { shown = ask.description; return accept; });
    await reviewLeftNote("ax-meetings-local-note");
    assert.match(shown, /signed out words/);
    assert.equal(deviceNotices.get().leftNotes.length, 1);
    assert.equal(readLocalNote(), null);
    accept = true;
    await reviewLeftNote("ax-meetings-local-note");
    assert.equal(deviceNotices.get().leftNotes.length, 0);
    setNoteInfo({ venue: "synthetic room" });
    flushLocalNote();
    assert.deepEqual([readLocalNote()?.info.title, readLocalNote()?.info.venue], ["signed out words", "synthetic room"]);
  });

  it("sends what was typed during an unnamed page's recording with it", async () => {
    asProductPage(true);
    const key = await recordOffline();
    await typeTitle("typed while recording");
    online = true;
    liveStore.set({ link: "up" });
    await until(() => titlesSentTo(sidOf(key)).length > 0);
    assert.deepEqual(titlesSentTo(sidOf(key)), ["typed while recording"]);
  });

  async function leaveDraftAndReload(title: string) {
    await typeTitle(title);
    await bindNote(null, []);
    const kept = localStorage.getItem("ax-meetings-local-note")!;
    clearLocalNote();
    localStorage.setItem("ax-meetings-local-note", kept);
    await bindLocal();
  }
  const everythingSent = () => JSON.stringify([posts, [...jobs.values()]]);

  it("keeps an earlier person's draft out of the next recording on an unnamed page", async () => {
    asProductPage(true);
    await leaveDraftAndReload("an earlier person's draft");
    const key = await recordOffline();
    assert.notEqual(noteStore.get().info.title, "an earlier person's draft");
    await typeTitle("the recorder's words");
    await stopOffline(key);
    assert.equal(jobs.get(key)?.stopBody.title, "the recorder's words");
    assert.doesNotMatch(everythingSent(), /earlier person/);
    await reconnect();
    assert.doesNotMatch(everythingSent(), /earlier person/);
    assert.equal(readLocalNote()?.info.title, "an earlier person's draft");
  });

  it("keeps an earlier person's draft out of a file upload on an unnamed page", async () => {
    asProductPage(true);
    await leaveDraftAndReload("an earlier person's draft");
    online = true;
    liveStore.set({ link: "up" });
    onFileChosen(new File(["synthetic audio"], "example.wav", { type: "audio/wav" }));
    await uploadAndMake({ force_short: true, shortConfirmed: true });
    assert.ok(posts.some((p) => p.path.endsWith("/upload")));
    assert.doesNotMatch(everythingSent(), /earlier person/);
    assert.equal(readLocalNote()?.info.title, "an earlier person's draft");
  });

  it("keeps an earlier person's draft out of the next temporary recording", async () => {
    await signOutOffline();
    answerMemoQuestion(false);
    await leaveDraftAndReload("an earlier person's draft");
    const key = await recordOffline();
    await stopOffline(key);
    assert.doesNotMatch(everythingSent(), /earlier person/);
    assert.equal(readLocalNote()?.info.title, "an earlier person's draft");
  });

  it("takes what the same person typed just before recording", async () => {
    await signOutOffline();
    await typeTitle("typed just before");
    const key = await recordOffline();
    await stopOffline(key);
    assert.equal(jobs.get(key)?.stopBody.title, "typed just before");
  });

  it("shows an interrupted temporary recording's words but leaves them with it", async () => {
    const key = await interruptedTemporary("typed while recording");
    const [left] = leftNotes(new Set([key]));
    assert.equal(left?.note.info.title, "typed while recording");
    assert.equal(left.takeable, false);
  });

  it("does not write over an earlier person's draft after a cancelled recording", async () => {
    await signOutOffline();
    answerMemoQuestion(false);
    await leaveDraftAndReload("an earlier person's draft");
    const key = await recordOffline();
    await typeTitle("the recorder's words");
    pending.push(cancelRecording());
    await until(() => !jobs.has(key));
    await tick();
    assert.equal(noteStore.get().info.title, "an earlier person's draft");
    setNoteInfo({ venue: "synthetic room" });
    flushLocalNote();
    assert.equal(readLocalNote()?.info.title, "an earlier person's draft");
    assert.deepEqual(deviceNotices.get().leftNotes.map((x) => x.takeable), [true]);
  });

  it("keeps one person's follow-up words out of a temporary recording under another ID", async () => {
    await signOutOffline();
    answerMemoQuestion(false);
    await stopOffline(await recordOffline());
    await typeTitle("follow-up words");
    temporaryAccount.set({ id: "b@example.com" });
    const second = await recordOffline();
    await stopOffline(second);
    assert.notEqual(jobs.get(second)?.stopBody.title, "follow-up words");
    assert.equal(readLocalNote()?.info.title, "follow-up words");
  });

  function answerMemoQuestion(carry: boolean) {
    const asked: ConfirmAsk[] = [];
    stopAnswering();
    stopAnswering = answerConfirms((ask) => {
      if (ask.title !== MEMO_QUESTION) return true;
      asked.push(ask);
      return carry;
    });
    return asked;
  }

  it("asks about a memo typed before a temporary recording and sends it when taken", async () => {
    await signOutOffline();
    await typeTitle("typed before recording");
    const asked = answerMemoQuestion(true);
    const key = await recordOffline();
    assert.equal(asked.length, 1);
    assert.match(asked[0].description, /typed before recording/);
    assert.deepEqual([asked[0].confirmLabel, asked[0].cancelLabel], ["담기", "담지 않기"]);
    assert.equal(jobs.get(key)?.deviceStart?.title, "typed before recording");
    await stopOffline(key);
    assert.equal(jobs.get(key)?.stopBody.title, "typed before recording");
    assert.equal(readLocalNote()?.info.title, "");
  });

  it("leaves a declined memo out of the recording and keeps it, asking again after a reload", async () => {
    await signOutOffline();
    await typeTitle("someone else's memo");
    const asked = answerMemoQuestion(false);
    const key = await recordOffline();
    assert.notEqual(noteStore.get().info.title, "someone else's memo");
    await stopOffline(key);
    assert.doesNotMatch(everythingSent(), /someone else/);
    assert.equal(readLocalNote()?.info.title, "someone else's memo");
    await leaveDraftAndReload("someone else's memo");
    await stopOffline(await recordOffline());
    assert.equal(asked.length, 2);
    assert.doesNotMatch(everythingSent(), /someone else/);
    await signInAndClaim(key);
    await until(() => stops().length > 0);
    assert.doesNotMatch(everythingSent(), /someone else/);
    assert.equal(localStorage.getItem("ax-meetings-local-note")?.includes("someone else's memo"), true);
  });

  it("takes an earlier draft found after a reload when the person says so", async () => {
    await signOutOffline();
    await leaveDraftAndReload("my own draft");
    answerMemoQuestion(true);
    const key = await recordOffline();
    assert.equal(jobs.get(key)?.deviceStart?.title, "my own draft");
    await stopOffline(key);
    assert.equal(jobs.get(key)?.stopBody.title, "my own draft");
  });

  it("asks nothing when there is no memo before a temporary recording", async () => {
    await signOutOffline();
    writeLocalNote({ info: EMPTY_LOCAL_INFO, blocks: [], sent: null });
    const asked = answerMemoQuestion(false);
    await stopOffline(await recordOffline());
    assert.deepEqual(asked, []);
  });

  it("asks nothing before a signed-in recording", async () => {
    await openPageAs("a@example.com", "a");
    await typeTitle("my memo");
    const asked = answerMemoQuestion(false);
    await stopOffline(await recordOffline());
    assert.deepEqual(asked, []);
    assert.equal([...jobs.values()][0]?.stopBody.title, "my memo");
  });

  const SHARED = "ax-meetings-local-note";
  const saveFromAnotherTab = (title: string, at = SHARED) =>
    localStorage.setItem(at, JSON.stringify({ v: 1, by: "", info: { ...EMPTY_LOCAL_INFO, title }, blocks: [] }));

  it("asks about and keeps a memo another tab saved while this tab showed none", async () => {
    await signOutOffline();
    writeLocalNote({ info: EMPTY_LOCAL_INFO, blocks: [], sent: null });
    await bindLocal();
    saveFromAnotherTab("typed in another tab");
    const asked = answerMemoQuestion(false);
    await stopOffline(await recordOffline());
    assert.match(asked[0]?.description ?? "", /another tab/);
    assert.equal(readLocalNote()?.info.title, "typed in another tab");
    assert.match(localStorage.getItem(SHARED) ?? "", /another tab/);
    assert.doesNotMatch(everythingSent(), /another tab/);
  });

  it("takes another tab's newer memo instead of overwriting it with this tab's old one", async () => {
    await signOutOffline();
    await typeTitle("old words");
    saveFromAnotherTab("newer words");
    const asked = answerMemoQuestion(true);
    const key = await recordOffline();
    assert.match(asked[0].description, /newer words/);
    await stopOffline(key);
    assert.equal(jobs.get(key)?.stopBody.title, "newer words");
  });

  it("asks again when another tab saves a memo while the question is open", async () => {
    await signOutOffline();
    await typeTitle("first words");
    const asked: string[] = [];
    stopAnswering();
    stopAnswering = answerConfirms((ask) => {
      if (asked.push(ask.description) === 1) saveFromAnotherTab("saved while asking");
      return true;
    });
    const key = await recordOffline();
    await stopOffline(key);
    assert.equal(asked.length, 2);
    assert.match(asked[1], /saved while asking/);
    assert.equal(jobs.get(key)?.stopBody.title, "saved while asking");
  });

  it("does not remove a memo another tab saves while the recording is starting", async () => {
    await signOutOffline();
    await typeTitle("taken words");
    mock.method(outbox, "putJob", async (j: OutJob) => {
      if (!jobs.has(j.key)) saveFromAnotherTab("saved while starting");
      jobs.set(j.key, structuredClone(j));
      return j.key;
    });
    await stopOffline(await recordOffline());
    assert.match(localStorage.getItem(SHARED) ?? "", /saved while starting/);
  });

  it("does not overwrite another tab's memo when a signed-in recording starts", async () => {
    await openPageAs("a@example.com", "a");
    await typeTitle("old words");
    saveFromAnotherTab("newer words", `${SHARED}:a@example.com`);
    const key = await recordOffline();
    await stopOffline(key);
    assert.equal(jobs.get(key)?.stopBody.title, "newer words");
  });

  const onDevice = () => JSON.stringify([...jobs.values()])
    + Array.from({ length: localStorage.length }, (_, i) => localStorage.getItem(localStorage.key(i)!)).join();
  const mustKeep = (...words: string[]) => { for (const w of words) assert.ok(onDevice().includes(w), `${w} is gone from this device`); };
  const otherTab = {
    "saved other words": (at: string) => saveFromAnotherTab("THEIRS", at),
    "erased its words": (at: string) => saveFromAnotherTab("", at),
    "removed the note": (at: string) => localStorage.removeItem(at),
  };
  const starts = [["a taken temporary", false, true], ["a declined temporary", false, false], ["a signed-in", true, true]] as const;

  for (const [who, signed, take] of starts) {
    for (const [did, act] of Object.entries(otherTab)) {
      it(`keeps the memo on screen when another tab ${did} before ${who} recording`, async () => {
        await (signed ? openPageAs("a@example.com", "a") : signOutOffline());
        await typeTitle("MINE");
        act(signed ? `${SHARED}:a@example.com` : SHARED);
        const asked = answerMemoQuestion(take);
        const key = await recordOffline();
        assert.equal(asked.length, signed ? 0 : 1);
        const theirs = did === "saved other words";
        mustKeep("MINE");
        if (theirs) await until(() => deviceNotices.get().leftNotes.some((x) => x.fromTab));
        await stopOffline(key);
        await tick();
        mustKeep("MINE", ...(theirs ? ["THEIRS"] : []));
        if (!take) assert.doesNotMatch(everythingSent(), /MINE|THEIRS/);
        else if (!theirs) assert.equal(jobs.get(key)?.stopBody.title, "MINE");
        else assert.equal(deviceNotices.get().leftNotes.length, 1, "the other words can be read from the notice");
      });
    }

    it(`keeps another tab's memo when this tab types on before ${who} recording`, async () => {
      await (signed ? openPageAs("a@example.com", "a") : signOutOffline());
      await typeTitle("first words");
      saveFromAnotherTab("THEIRS", signed ? `${SHARED}:a@example.com` : SHARED);
      await typeTitle("MINE");
      answerMemoQuestion(take);
      const key = await recordOffline();
      await stopOffline(key);
      mustKeep("MINE", "THEIRS");
      if (take) assert.equal(jobs.get(key)?.stopBody.title, "MINE");
      assert.doesNotMatch(everythingSent(), /THEIRS/);
    });
  }

  it("keeps a memo another tab saved during a signed-in recording out of it", async () => {
    await openPageAs("a@example.com", "a");
    await typeTitle("MINE");
    const key = await recordOffline();
    saveFromAnotherTab("THEIRS", `${SHARED}:a@example.com`);
    await stopOffline(key);
    await tick();
    assert.equal(jobs.get(key)?.stopBody.title, "MINE");
    mustKeep("THEIRS");
    await until(() => deviceNotices.get().leftNotes.some((x) => x.fromTab));
    await reconnect();
    assert.doesNotMatch(everythingSent(), /THEIRS/);
    mustKeep("THEIRS");
  });

  it("sends or keeps both tabs' memos when a connected recording starts", async () => {
    await openPageAs("a@example.com", "a");
    await typeTitle("MINE");
    saveFromAnotherTab("THEIRS", `${SHARED}:a@example.com`);
    online = true;
    liveStore.set({ link: "up" });
    await startRecording();
    assert.equal(flowStore.get().isRecording, true);
    await until(() => deviceNotices.get().leftNotes.some((x) => x.fromTab));
    pending.push(stopRecording());
    await until(() => !flowStore.get().isRecording);
    for (const words of ["MINE", "THEIRS"]) assert.ok((everythingSent() + onDevice()).includes(words), `${words} is gone`);
  });

  const NOTE_KEYS = /^ax-meetings-local-note/;
  const storedNotes = () => Array.from({ length: localStorage.length }, (_, i) => localStorage.key(i)!)
    .filter((at) => NOTE_KEYS.test(at)).map((at) => [at, localStorage.getItem(at)!] as const);
  const ACCOUNT_NOTE = `${SHARED}:a@example.com`;
  type Leave = "closes while recording" | "closes while recording, on the version before this one" | "types on after stopping" | "cancels";

  async function anotherTab(leave: Leave): Promise<() => Promise<void>> {
    await openPageAs("a@example.com", "a");
    const key = await recordOffline();
    await typeTitle("THEIRS DURING");
    if (leave === "types on after stopping") {
      await stopOffline(key);
      await typeTitle("THEIRS AFTER");
    }
    const renamed = (text: string) => text.replaceAll(key, "theirs");
    const notes = storedNotes().map(([at, text]) => [renamed(at), renamed(text)] as const);
    const words = notes.find(([, text]) => text.includes("THEIRS"))![1];
    const theirJob = JSON.parse(renamed(JSON.stringify(jobs.get(key)))) as OutJob;
    if (leave === "cancels") Object.assign(theirJob, { step: "discard", sid: sidOf("theirs") });
    const audio = [...chunks.values()].filter((c) => c.sid === key).map((c) => ({ ...c, sid: "theirs" }));
    if (flowStore.get().isRecording) await stopOffline(key);
    await reconnect();
    flowStore.set({ held: null });
    online = false;
    liveStore.set({ link: "down" });
    clearLocalNote();
    for (const [at] of storedNotes()) localStorage.removeItem(at);
    posts.length = 0;
    await openPageAs("a@example.com", "a");
    readLocalNote();
    return async () => {
      if (leave.endsWith("before this one")) {
        localStorage.setItem(ACCOUNT_NOTE, JSON.stringify({ ...JSON.parse(words), owner: "theirs" }));
      } else for (const [at, text] of notes) localStorage.setItem(at, text);
      jobs.set("theirs", theirJob);
      for (const c of audio) chunks.set(`theirs:${c.seq}`, c);
    };
  }

  async function resumeTheirs() {
    online = true;
    liveStore.set({ link: "up" });
    resumeDeviceJobs();
    await until(() => !jobs.has("theirs"));
    await tick();
  }
  const stopTitle = (key: string) => posts.find((p) => p.path.endsWith("/stop") && p.body?.session_id === sidOf(key))?.body?.title;
  const allNotes = () => JSON.stringify(storedNotes());

  for (const leave of ["closes while recording", "closes while recording, on the version before this one"] as const) {
    for (const mine of ["", "MINE"]) {
      it(`gives a recording its own memo when a tab showing ${mine ? "another memo" : "none"} finishes it after its tab ${leave}`, async () => {
        const theyLeave = await anotherTab(leave);
        if (mine) await typeTitle(mine);
        await theyLeave();
        await resumeTheirs();
        assert.equal(stopTitle("theirs"), "THEIRS DURING");
        assert.equal(readLocalNote()?.info.title ?? "", mine);
        assert.equal(noteStore.get().mode === "local" ? noteStore.get().info.title : "", mine);
        assert.doesNotMatch(allNotes(), /THEIRS/);
        online = false;
        liveStore.set({ link: "down" });
        const next = await recordOffline();
        await stopOffline(next);
        assert.equal(jobs.get(next)?.stopBody.title ?? "", mine);
      });
    }
  }

  for (const mine of ["", "MINE"]) {
    for (const leave of ["closes while recording", "closes while recording, on the version before this one"] as const) it(`keeps another tab's recording memo out of a recording started ${mine ? "over another memo" : "with none"} after its tab ${leave}`, async () => {
      const theyLeave = await anotherTab(leave);
      if (mine) await typeTitle(mine);
      await theyLeave();
      const next = await recordOffline();
      await stopOffline(next);
      assert.equal(jobs.get(next)?.stopBody.title ?? "", mine);
      assert.doesNotMatch(JSON.stringify([...jobs.values()]), /THEIRS/);
      assert.deepEqual(deviceNotices.get().leftNotes, [], "a memo that goes with its recording needs no question");
      await resumeTheirs();
      assert.equal(stopTitle("theirs"), "THEIRS DURING");
    });

    it(`moves what was typed after stopping into its meeting from a tab showing ${mine ? "another memo" : "none"}`, async () => {
      const theyLeave = await anotherTab("types on after stopping");
      if (mine) await typeTitle(mine);
      await theyLeave();
      await resumeTheirs();
      assert.equal(stopTitle("theirs"), "THEIRS DURING");
      assert.deepEqual(titlesSentTo(sidOf("theirs")), ["THEIRS AFTER"]);
      assert.equal(readLocalNote()?.info.title ?? "", mine);
      assert.doesNotMatch(allNotes(), /THEIRS/);
    });

    it(`keeps a cancelled recording's memo when a tab showing ${mine ? "another memo" : "none"} finishes the cancelling`, async () => {
      const theyLeave = await anotherTab("cancels");
      if (mine) await typeTitle(mine);
      await theyLeave();
      await resumeTheirs();
      assert.doesNotMatch(everythingSent(), /THEIRS/);
      mustKeep("THEIRS DURING", mine);
      const shown = [readLocalNote()?.info.title, ...leftNotes(new Set()).map((x) => x.note.info.title)];
      assert.ok(shown.includes("THEIRS DURING"), "the words can be read");
    });
  }

  it("moves words typed after stopping into their meeting even when another tab has written over them", async () => {
    const theyLeave = await anotherTab("types on after stopping");
    await theyLeave();
    await typeTitle("MINE");
    await resumeTheirs();
    assert.deepEqual(titlesSentTo(sidOf("theirs")), ["THEIRS AFTER"]);
    assert.equal(readLocalNote()?.info.title, "MINE");
    assert.doesNotMatch(allNotes(), /THEIRS/);
  });

  describe("through the cloud intake", () => {
    const seals: Record<string, any>[] = [];
    let memoServer: MeetingServer;
    beforeEach(async () => {
      seals.length = 0;
      memoServer = new MeetingServer();
      await openPageAs("a@example.com", "a");
      forgetIntake();
      localStorage.setItem("realminute-intake", JSON.stringify({ url: "https://intake.example", key: "test-key", expiresAt: Date.now() / 1000 + 86400, record: true }));
      const server = globalThis.fetch;
      mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
        const u = new URL(url, "http://localhost");
        if (online && u.searchParams.get("part") === "memo") return Response.json({ ok: true, ...memoServer.inputs() });
        if (online && u.pathname.endsWith("/memo") && String(init?.body).includes('"memo_lines"')) return memoServer.memo(JSON.parse(String(init?.body)));
        if (u.origin !== "https://intake.example" || !online) return server(url, init);
        if (init?.method === "POST" && String(init.body).includes('"after"')) seals.push(JSON.parse(String(init.body)));
        const done = seals.length > 0;
        return Response.json({ ok: true, parts: [], sealed: done, done, session_id: done ? "cloud-meeting" : null });
      });
    });
    afterEach(forgetIntake);

    async function recordInCloud() {
      const before = new Set(jobs.keys());
      await startRecording();
      await until(() => jobs.size > before.size);
      const key = [...jobs.keys()].find((k) => !before.has(k))!;
      assert.ok(jobs.get(key)?.cloudStart);
      return key;
    }

    it("keeps a stopped recording's memo out of the next recording", async () => {
      const first = await recordInCloud();
      await typeTitle("FIRST");
      await stopOffline(first);
      assert.equal(jobs.get(first)?.stopBody.title, "FIRST");
      assert.equal(readLocalNote()?.info.title, "FIRST", "the words stay on screen until the meeting opens");
      const second = await recordInCloud();
      assert.equal(readLocalNote()?.info.title, "");
      await stopOffline(second);
      assert.equal(jobs.get(second)?.stopBody.title, "");
      assert.equal(jobs.get(second)?.cloudStart?.title ?? "", "");
    });

    it("keeps a stopped recording's memo out of a file uploaded next", async () => {
      const first = await recordInCloud();
      await typeTitle("FIRST");
      await stopOffline(first);
      onFileChosen(new File(["synthetic audio"], "example.wav", { type: "audio/wav" }));
      pending.push(uploadAndMake({ force_short: true, shortConfirmed: true }));
      await until(() => [...jobs.values()].some((j) => j.origin === "upload"));
      const upload = [...jobs.values()].find((j) => j.origin === "upload");
      assert.doesNotMatch(JSON.stringify([upload?.uploadQuery, upload?.stopBody]), /FIRST/);
    });

    function resumeInCloud(key: string, step: OutJob["step"]) {
      jobs.set(key, {
        key, origin: "recording", sid: null, step, produced: 0, elapsedSec: 5, stopBody: {}, forceShort: false,
        extraPaths: [], attachments: [], updatedAt: 0, noteKey: "local", devicePrincipal: "a".repeat(64), cloudStart: {}, bytes: 0,
      });
      online = true;
      liveStore.set({ link: "up" });
      resumeDeviceJobs();
    }

    it("gives an interrupted recording all its own memo and none of the finishing tab's", async () => {
      await typeTitle("MINE");
      localStorage.setItem("ax-meetings-local-note:recording:a%40example.com:theirs-in-cloud", JSON.stringify({
        v: 1, by: "a@example.com", info: { ...EMPTY_LOCAL_INFO, title: "THEIRS", agenda: "THEIR AGENDA" }, blocks: [], sent: null, owner: "theirs-in-cloud",
      }));
      resumeInCloud("theirs-in-cloud", "recording");
      const memos = () => posts.filter((p) => p.path.endsWith("/memo") && p.body?.session_id === "cloud-meeting").map((p) => p.body?.info_cas);
      await until(() => memos().length > 0);
      assert.equal(seals[0].meta.stop.title, "THEIRS");
      assert.equal(memos()[0].agenda?.value, "THEIR AGENDA");
      assert.equal(memos()[0].title, undefined, "what went with the audio is not sent again");
      assert.doesNotMatch(everythingSent(), /MINE/);
      assert.equal(readLocalNote()?.info.title, "MINE");
    });

    it("does not take the finishing tab's memo when the recording has none", async () => {
      await typeTitle("MINE");
      resumeInCloud("blank-in-cloud", "chunks");
      await until(() => jobs.get("blank-in-cloud")?.sid === "cloud-meeting");
      await tick();
      assert.doesNotMatch(everythingSent(), /MINE/);
      assert.equal(readLocalNote()?.info.title, "MINE");
    });

    const ON_MAIN = { ...EMPTY_LOCAL_INFO, title: "MAIN MEMO", agenda: "MAIN AGENDA" };
    const saveOnMain = (sent: typeof ON_MAIN | null = null, info = ON_MAIN) =>
      localStorage.setItem(SHARED, JSON.stringify({
        v: 1, info, blocks: [{ id: "main-line", text: "MAIN LINE", clockTs: null, audioSec: null, source: null, updatedTs: null }], sent: sent && { info: sent, blocks: [] },
      }));
    const PRINCIPAL = "realminute:device-recording-principal";
    const EMPTY_ID = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855";
    const signIns = {
      "a named account": () => openPageAs("a@example.com", "a"),
      "an account the page does not name": () => openPageAs("", "a"),
      "the only person of a personal server": async () => {
        await bindNote(null, []);
        config.userEmail = "";
        localStorage.setItem(PRINCIPAL, EMPTY_ID);
        await bindLocal();
      },
    };
    const waits = {
      "an interrupted cloud recording": { step: "recording", cloudStart: {}, bytes: 0 },
      "a finished cloud recording": { step: "chunks", cloudStart: {}, bytes: 0, stopBody: { title: "MAIN MEMO" } },
      "a sealed cloud recording": { step: "chunks", cloudStart: {}, bytes: 0, stopBody: { title: "MAIN MEMO" }, cloudSealed: true, cloudAfter: "stop" },
      "an interrupted offline recording": { step: "recording", deviceStart: {} },
      "a finished offline recording": { step: "chunks", deviceStart: {}, stopBody: { title: "during" } },
    } satisfies Record<string, Partial<OutJob>>;
    let made = 0;
    function waitOnMain(wait: Partial<OutJob>, principal = localStorage.getItem(PRINCIPAL)!): string {
      const key = `main-${made++}`;
      jobs.set(key, {
        key, origin: "recording", sid: null, step: "recording", produced: wait.deviceStart ? 1 : 0, elapsedSec: 5, stopBody: {}, forceShort: false,
        extraPaths: [], attachments: [], updatedAt: 0, noteKey: "local", devicePrincipal: principal, ...wait,
        ...(wait.deviceStart ? { deviceStart: { device_recording_key: key } } : {}),
      });
      if (wait.deviceStart) chunks.set(`${key}:0`, { sid: key, seq: 0, blob: new Blob([AUDIO]) });
      return key;
    }
    async function update(open: () => Promise<void>, save: () => void) {
      await bindNote(null, []);
      clearLocalNote();
      for (const [at] of storedNotes()) localStorage.removeItem(at);
      config.userEmail = "nobody@example.com";
      readLocalNote();
      save();
      await open();
    }
    async function goOnline() {
      online = true;
      liveStore.set({ link: "up" });
      resumeDeviceJobs();
    }
    async function goOffline() {
      online = false;
      liveStore.set({ link: "down" });
    }
    const sentTo = (key: string, cloud = false) => {
      const sid = cloud ? "cloud-meeting" : sidOf(key);
      const memo = posts.filter((p) => p.path.endsWith("/memo") && p.body?.session_id === sid).map((p) => p.body?.info_cas ?? {});
      const stop = cloud ? seals.map((x) => x.meta.stop).find((x) => x?.title) : posts.find((p) => p.path.endsWith("/stop") && p.body?.session_id === sid)?.body;
      return { title: memo.map((x) => x.title?.value).find(Boolean) ?? stop?.title, agenda: memo.map((x) => x.agenda?.value).find(Boolean) ?? stop?.agenda, lines: JSON.stringify([stop?.memo_blocks, memoServer.memoFile]) };
    };
    async function nextRecording() {
      const before = new Set(jobs.keys());
      await startRecording();
      await until(() => jobs.size > before.size);
      const key = [...jobs.keys()].find((k) => !before.has(k))!;
      await stopOffline(key);
      return JSON.stringify(jobs.get(key));
    }

    for (const [who, signIn] of Object.entries(signIns)) for (const [what, wait] of Object.entries(waits)) {
      const cloud = "cloudStart" in wait;
      const waiting = async (save: () => void) => {
        let key = "";
        await update(async () => {
          await signIn();
          key = waitOnMain(wait);
          if ("cloudSealed" in wait) seals.push({ meta: { stop: wait.stopBody } });
        }, save);
        return key;
      };
      const sent = what.includes("cloud") && what !== "an interrupted cloud recording" ? { ...ON_MAIN, agenda: "" } : null;

      it(`gives ${what} the memo the main version saved for ${who}`, async () => {
        const key = await waiting(() => saveOnMain(sent));
        await goOnline();
        await until(() => sentTo(key, cloud).agenda === "MAIN AGENDA");
        await until(() => sentTo(key, cloud).lines.includes("MAIN LINE"));
        await until(() => !/MAIN/.test(allNotes()));
        assert.equal(sentTo(key, cloud).title, "MAIN MEMO");
        assert.equal(readLocalNote()?.info.title ?? "", "");
        await goOffline();
        assert.doesNotMatch(await nextRecording(), /MAIN/);
      });

      it(`keeps that memo of ${who} out of a recording started before ${what} is sent`, async () => {
        const key = await waiting(() => saveOnMain(sent));
        assert.doesNotMatch(await nextRecording(), /MAIN/);
        await goOnline();
        await until(() => sentTo(key, cloud).agenda === "MAIN AGENDA");
        await until(() => sentTo(key, cloud).lines.includes("MAIN LINE"));
        assert.equal(sentTo(key, cloud).title, "MAIN MEMO");
      });
    }

    it("gives a file still uploading the main version memo when the page opens", async () => {
      forgetIntake();
      await update(signIns["a named account"], () => saveOnMain({ ...ON_MAIN, agenda: "" }));
      const key = waitOnMain({ origin: "upload", step: "upload", file: new File(["synthetic audio"], "example.wav", { type: "audio/wav" }), uploadQuery: "title=MAIN", devicePrincipal: undefined, account: "a".repeat(64) });
      online = true;
      liveStore.set({ link: "up" });
      pending.push(recoverLast(true));
      await until(() => stops().length > 0);
      assert.equal(stops()[0].body?.agenda, "MAIN AGENDA");
      await until(() => !jobs.has(key));
      assert.doesNotMatch(allNotes(), /MAIN/);
    });

    it("keeps a waiting recording's main version memo out of a file uploaded next", async () => {
      await update(signIns["a named account"], saveOnMain);
      waitOnMain(waits["an interrupted cloud recording"]);
      onFileChosen(new File(["synthetic audio"], "example.wav", { type: "audio/wav" }));
      pending.push(uploadAndMake({ force_short: true, shortConfirmed: true }));
      const upload = () => [...jobs.values()].find((j) => j.origin === "upload");
      await until(() => !!upload());
      assert.doesNotMatch(JSON.stringify([upload()?.uploadQuery, upload()?.stopBody]), /MAIN/);
      mustKeep("MAIN MEMO");
    });

    it("keeps a main version memo out of a recording made after the page found none waiting", async () => {
      await update(signIns["a named account"], saveOnMain);
      await recoverLast(true);
      const key = waitOnMain(waits["an interrupted offline recording"]);
      await goOnline();
      await until(() => !jobs.has(key));
      assert.doesNotMatch(everythingSent(), /MAIN/);
      assert.equal(readLocalNote()?.info.title, "MAIN MEMO");
    });

    async function numberedByAnotherTab(key: string) {
      const account = "ax-meetings-local-note:a@example.com";
      const memo = JSON.parse(localStorage.getItem(account)!);
      localStorage.setItem(`ax-meetings-local-note:recording:a%40example.com:${key}`, JSON.stringify({ ...memo, by: "a@example.com", owner: key }));
      localStorage.removeItem(account);
    }

    for (const typed of [false, true]) for (const delivered of [false, true]) {
      it(`keeps a main version memo another tab gave its recording out of the next one${typed ? ", typed on since" : ""}${delivered ? ", once delivered" : ""}`, async () => {
        await update(signIns["a named account"], saveOnMain);
        const key = waitOnMain(waits["an interrupted cloud recording"]);
        await numberedByAnotherTab(key);
        if (delivered) {
          jobs.delete(key);
          for (const [at] of storedNotes()) localStorage.removeItem(at);
        }
        if (typed) for (const words of ["MAIN MEMO typed", "MAIN MEMO typed on"]) await typeTitle(words);
        assert.doesNotMatch(await nextRecording(), /MAIN/);
        if (typed) await until(() => deviceNotices.get().leftNotes.length === 1);
        if (typed) mustKeep("MAIN MEMO typed on");
        if (!delivered) assert.match(localStorage.getItem(`ax-meetings-local-note:recording:a%40example.com:${key}`) ?? "", /MAIN MEMO/);
      });
    }

    it("gives words typed on a delivered main version memo to no other waiting recording", async () => {
      await update(signIns["a named account"], saveOnMain);
      const key = waitOnMain(waits["an interrupted cloud recording"]);
      await numberedByAnotherTab(key);
      jobs.delete(key);
      for (const [at] of storedNotes()) localStorage.removeItem(at);
      await typeTitle("MAIN MEMO typed on");
      const other = waitOnMain(waits["an interrupted offline recording"]);
      await goOnline();
      await until(() => !jobs.has(other));
      assert.doesNotMatch(everythingSent(), /MAIN/);
      mustKeep("MAIN MEMO typed on");
    });

    it("does not call a main version memo the person's own while the kept recordings cannot be read", async () => {
      await update(signIns["a named account"], saveOnMain);
      const key = waitOnMain(waits["an interrupted offline recording"]);
      const reads = mock.method(outbox, "jobs", async () => []);
      await recoverLast(true);
      reads.mock.mockImplementation(async () => [...jobs.values()]);
      await goOnline();
      await until(() => sentTo(key).title === "MAIN MEMO");
    });

    it("carries no waiting recording's main version memo into a meeting made next", async () => {
      await update(signIns["a named account"], saveOnMain);
      waitOnMain(waits["an interrupted cloud recording"]);
      online = true;
      liveStore.set({ link: "up" });
      await newMeeting();
      assert.equal(prepares().length, 1);
      assert.doesNotMatch(JSON.stringify(prepares()), /MAIN/);
    });

    it("asks about a main version memo when two recordings wait for one", async () => {
      await update(signIns["a named account"], saveOnMain);
      waitOnMain(waits["an interrupted offline recording"]);
      waitOnMain(waits["an interrupted offline recording"]);
      assert.doesNotMatch(await nextRecording(), /MAIN/);
      await until(() => deviceNotices.get().leftNotes.length === 1);
      const [left] = deviceNotices.get().leftNotes;
      assert.deepEqual([left.takeable, left.fromTab], [true, false]);
      await goOnline();
      await until(() => stops().length >= 2);
      assert.doesNotMatch(everythingSent(), /MAIN/);
      mustKeep("MAIN MEMO", "MAIN AGENDA");
    });

    it("keeps a main version memo as the person's own note when no recording waits for it", async () => {
      await update(signIns["a named account"], saveOnMain);
      assert.match(await nextRecording(), /MAIN MEMO/);
    });

    it("keeps a main version memo when only a cancelled recording is left", async () => {
      await update(signIns["a named account"], saveOnMain);
      waitOnMain({ ...waits["an interrupted offline recording"], step: "discard" });
      assert.match(await nextRecording(), /MAIN MEMO/);
    });

    it("leaves a main version memo to the other account whose recording waits for it", async () => {
      const everyone = () => [...jobs.values()];
      const me = () => localStorage.getItem(PRINCIPAL);
      mock.method(outbox, "jobs", async () => everyone().filter((j) => j.devicePrincipal === me()));
      mock.method(outbox, "others", async () => everyone().filter((j) => j.devicePrincipal !== me()));
      await update(() => openPageAs("b@example.com", "b"), saveOnMain);
      const key = waitOnMain(waits["an interrupted offline recording"], "a".repeat(64));
      const mine = await nextRecording();
      assert.doesNotMatch(mine, /MAIN/);
      await tick();
      assert.deepEqual(deviceNotices.get().leftNotes, [], "it goes with its own recording");
      assert.equal(readLocalNote()?.info.title ?? "", "");
      jobs.delete(JSON.parse(mine).key);
      await openPageAs("a@example.com", "a");
      await goOnline();
      await until(() => sentTo(key).title === "MAIN MEMO");
      assert.doesNotMatch(allNotes(), /MAIN/);
    });

    it("gives the recording what was typed on the main version memo before the recording was found", async () => {
      await update(signIns["a named account"], saveOnMain);
      setNoteInfo({ venue: "TYPED SINCE" });
      flushLocalNote();
      waitOnMain(waits["an interrupted offline recording"]);
      await goOnline();
      await until(() => stops().length > 0);
      assert.deepEqual([stops()[0].body?.title, stops()[0].body?.venue], ["MAIN MEMO", "TYPED SINCE"]);
    });

    it("does not replace a recording's own memo with one a main version tab saves later", async () => {
      await openPageAs("a@example.com", "a");
      await bindLocal();
      const key = await recordInCloud();
      await typeTitle("OWN WORDS");
      await stopOffline(key);
      await openPageAs("nobody@example.com", "b");
      closeRecordingNote();
      await openPageAs("a@example.com", "a");
      saveOnMain();
      assert.doesNotMatch(await nextRecording(), /MAIN|OWN/);
      assert.match(allNotes(), /OWN WORDS/);
      mustKeep("MAIN MEMO");
    });

    for (const what of ["an interrupted cloud recording", "an interrupted offline recording"] as const) {
      it(`asks on a team server before anyone gets a main version memo while ${what} waits`, async () => {
        asProductPage(true);
        await update(signIns["a named account"], saveOnMain);
        waitOnMain(waits[what]);
        assert.doesNotMatch(await nextRecording(), /MAIN/);
        await until(() => deviceNotices.get().leftNotes.length === 1);
        assert.equal(deviceNotices.get().leftNotes[0].takeable, true);
        mustKeep("MAIN MEMO", "MAIN AGENDA");
      });

      it(`asks before a signed-out recording takes a main version memo while ${what} waits`, async () => {
        await update(async () => { await signOutOffline(); asProductPage(false); await bindLocal(); }, saveOnMain);
        waitOnMain(waits[what], "a".repeat(64));
        const asked = answerMemoQuestion(false);
        const next = await nextRecording();
        assert.equal(asked.length, 1);
        assert.doesNotMatch(next, /MAIN/);
        mustKeep("MAIN MEMO", "MAIN AGENDA");
      });
    }
  });

  it("offers no question about a memo another tab is still recording with", async () => {
    const theyLeave = await anotherTab("closes while recording");
    await theyLeave();
    await stopOffline(await recordOffline());
    await until(() => jobs.size === 2);
    assert.deepEqual(deviceNotices.get().leftNotes, []);
  });

  it("offers a recording memo to its account when the recording itself is gone", async () => {
    const theyLeave = await anotherTab("closes while recording");
    await theyLeave();
    jobs.delete("theirs");
    await stopOffline(await recordOffline());
    await until(() => deviceNotices.get().leftNotes.length === 1);
    assert.doesNotMatch(JSON.stringify([...jobs.values()]), /THEIRS/);
    await reconnect();
    const [left] = deviceNotices.get().leftNotes;
    assert.equal(left.takeable, true);
    assert.equal(left.fromTab, false, "it was not typed in two tabs");
    await reviewLeftNote(left.at);
    assert.equal(readLocalNote()?.info.title, "THEIRS DURING");
  });

  it("shows a recording memo without offering it while the kept recordings cannot be read", async () => {
    const theyLeave = await anotherTab("closes while recording");
    await theyLeave();
    assert.deepEqual(leftNotes("unreadable").map((x) => [x.note.info.title, x.takeable]), [["THEIRS DURING", false]]);
  });

  it("does not show a recording's memo to another account", async () => {
    const theyLeave = await anotherTab("closes while recording");
    await theyLeave();
    for (const who of ["b", ""]) {
      if (who) await openPageAs("b@example.com", who);
      else await signOutOffline();
      assert.equal(readLocalNote()?.info.title ?? "", "");
      assert.deepEqual(leftNotes(new Set()), []);
    }
  });

  it("keeps a declined memo another tab replaces while the recording is starting", async () => {
    await signOutOffline();
    await typeTitle("MINE");
    answerMemoQuestion(false);
    mock.method(outbox, "putJob", async (j: OutJob) => {
      if (!jobs.has(j.key)) saveFromAnotherTab("THEIRS");
      jobs.set(j.key, structuredClone(j));
      return j.key;
    });
    await stopOffline(await recordOffline());
    mustKeep("MINE", "THEIRS");
    assert.doesNotMatch(everythingSent(), /MINE|THEIRS/);
  });

  const attachedTo = (key: string) => jobs.get(key)!.attachments.map((a) => a.name);
  const listed = () => attachStore.get().items.map((p) => p.file.name);
  const attach = (name: string) => onAttachmentsChosen([new File(["synthetic notes"], name)]);

  it("leaves a declined file out of the recording and keeps it listed", async () => {
    await signOutOffline();
    attach("earlier.txt");
    let take = false;
    const asked: string[] = [];
    stopAnswering();
    stopAnswering = answerConfirms((ask) => { asked.push(ask.description); return take; });
    const key = await recordOffline();
    attach("own.txt");
    await stopOffline(key);
    assert.match(asked[0], /earlier\.txt/);
    assert.deepEqual(attachedTo(key), ["own.txt"]);
    assert.ok(listed().includes("earlier.txt"));
    take = true;
    const second = await recordOffline();
    await stopOffline(second);
    assert.equal(asked.length, 2);
    assert.deepEqual(attachedTo(second), ["earlier.txt"]);
  });

  it("asks nothing about files before a signed-in recording", async () => {
    await openPageAs("a@example.com", "a");
    attach("mine.txt");
    const asked: string[] = [];
    stopAnswering();
    stopAnswering = answerConfirms((ask) => { asked.push(ask.title); return false; });
    const key = await recordOffline();
    await stopOffline(key);
    assert.deepEqual(asked, []);
    assert.deepEqual(attachedTo(key), ["mine.txt"]);
  });

  it("names the meeting purpose when that is all the memo holds", async () => {
    await signOutOffline();
    await bindLocal();
    setNoteInfo({ meetingPurpose: MEETING_PURPOSE_OPTIONS[1].id });
    flushLocalNote();
    const asked = answerMemoQuestion(false);
    await stopOffline(await recordOffline());
    assert.ok(asked[0].description.includes(MEETING_PURPOSE_OPTIONS[1].label));
  });

  it("does not make another login's meeting from a page left open", async () => {
    asProductPage(true);
    await openPageAs("a@example.com", "a");
    online = true;
    liveStore.set({ link: "up" });
    let principal = "a";
    const answer = globalThis.fetch;
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) =>
      url.includes("device-profile") ? Response.json({ principal: principal.repeat(64) }) : answer(url, init));
    assert.equal(await recordingGate(), "ok");
    await typeTitle("words of the first account");
    principal = "b";
    assert.equal(await ensurePrepared(), null);
    assert.deepEqual(prepares(), []);
    onFileChosen(new File(["synthetic audio"], "example.wav", { type: "audio/wav" }));
    await uploadAndMake({ force_short: true, shortConfirmed: true });
    assert.equal(posts.some((p) => p.path.endsWith("/upload")), false);
    assert.equal(jobs.size, 0);
    assert.equal(flowStore.get().uploadDisabled, false, "the file can be sent again after signing in");
    assert.equal(readLocalNote()?.info.title, "words of the first account");
  });

  it("shows a cancelled temporary recording's words even when another tab wrote a note meanwhile", async () => {
    await signOutOffline();
    const key = await recordOffline();
    await typeTitle("cancelled words");
    localStorage.setItem("ax-meetings-local-note", JSON.stringify({ v: 1, by: "", info: { title: "other tab" }, blocks: [] }));
    pending.push(cancelRecording());
    await until(() => !jobs.has(key));
    assert.equal(readLocalNote()?.info.title, "other tab");
    assert.deepEqual(leftNotes(new Set()).map((x) => [x.note.info.title, x.takeable]), [["cancelled words", true]]);
  });

  it("never attaches a note on a team server page that names nobody", async () => {
    asProductPage(true);
    const key = await recordOffline();
    await stopOffline(key);
    await typeTitle("someone's words");
    await reconnect();
    assert.deepEqual(titlesSentTo(sidOf(key)), []);
    assert.equal(readLocalNote()?.info.title, "someone's words");
  });

  it("does not tie what is typed after a temporary recording to it", async () => {
    config.deviceOffline = true;
    localStorage.removeItem("realminute:device-recording-principal");
    temporaryAccount.set({ id: "demo-user" });
    const key = await recordOffline();
    assert.equal(readLocalNote()?.owner, undefined, "a window closed now must not leave the note tied");
    await stopOffline(key);
    await typeTitle("typed by whoever came next");
    assert.equal(readLocalNote()?.owner, undefined);
    jobs.get(key)!.devicePrincipal = "a".repeat(64);
    online = true;
    liveStore.set({ link: "up" });
    resumeDeviceJobs();
    await until(() => jobs.size === 0);
    assert.deepEqual(titlesSentTo(sidOf(key)), []);
    assert.equal(readLocalNote()?.info.title, "typed by whoever came next");
  });

  it("does not take the signed-in person's own draft into an interrupted temporary recording", async () => {
    await signInAs("local:a");
    writeLocalNote({ info: { ...EMPTY_LOCAL_INFO, title: "an unrelated draft" }, blocks: [], sent: null });
    await signInAs("local:a");
    jobs.set("interrupted", {
      key: "interrupted", origin: "recording", sid: null, step: "recording", produced: 1, elapsedSec: 5,
      stopBody: {}, forceShort: false, extraPaths: [], attachments: [], updatedAt: 0, noteKey: "local",
      devicePrincipal: "a".repeat(64), deviceStart: { device_recording_key: "interrupted", claimed_account: "demo-user" },
    });
    chunks.set("interrupted:0", { sid: "interrupted", seq: 0, blob: new Blob([AUDIO]) });
    online = true;
    liveStore.set({ link: "up" });
    resumeDeviceJobs();
    await until(() => posts.some((p) => p.path.endsWith("/stop")));
    assert.equal(posts.find((p) => p.path.endsWith("/stop"))!.body?.title, undefined);
    assert.equal(readLocalNote()?.info.title, "an unrelated draft");
  });

  it("keeps a note saved before notes were per account", async () => {
    localStorage.setItem("ax-meetings-local-note", JSON.stringify({ v: 1, info: { title: "older words" }, blocks: [] }));
    await signInAs("local:a");
    assert.equal(readLocalNote()?.info.title, "older words");
    await signInAs("local:b");
    assert.equal(readLocalNote(), null);
  });

  it("gives a proxy account the notes it kept under its e-mail, and nobody else's", async () => {
    asProductPage(true);
    const as = async (id: string, email: string) => {
      await bindNote(null, []);
      session().userId = id;
      config.userEmail = email;
      await bindLocal();
    };
    await as("", "owner@example.com");
    await typeTitle("older words");
    await as("", "other@example.com");
    await typeTitle("other words");
    await as("proxy-3", "third@example.com");
    assert.equal(readLocalNote(), null);
    assert.deepEqual(leftNotes(new Set()), []);
    await as("proxy-1", "owner@example.com");
    assert.equal(readLocalNote()?.info.title, "older words");
    await typeTitle("newer words");
    await as("proxy-1", "owner@example.com");
    assert.equal(readLocalNote()?.info.title, "newer words");
    await as("", "other@example.com");
    assert.equal(readLocalNote()?.info.title, "other words");
  });

  it("asks before giving a note saved before notes were per account to anyone on a team server", async () => {
    asProductPage(true);
    localStorage.setItem("ax-meetings-local-note", JSON.stringify({ v: 1, info: { title: "older words" }, blocks: [] }));
    await openPageAs("b@example.com", "b");
    assert.equal(readLocalNote(), null);
    assert.equal(leftNotes(new Set())[0]?.note.info.title, "older words");
  });

  it("asks before giving the oldest kind of draft to anyone on a team server", async () => {
    asProductPage(true);
    localStorage.setItem("ax-meetings-draft", JSON.stringify({ form: { title: "oldest words" }, blocks: [] }));
    localStorage.setItem("ax-meetings-local-note", JSON.stringify({ v: 1, by: "", info: EMPTY_LOCAL_INFO, blocks: [] }));
    await openPageAs("b@example.com", "b");
    importLegacyDraft();
    assert.equal(readLocalNote(), null);
    assert.equal(leftNotes(new Set())[0]?.note.info.title, "oldest words");
  });

  it("does not hand a note written while signed out to the next account", async () => {
    writeLocalNote({ info: { ...EMPTY_LOCAL_INFO, title: "signed out words" }, blocks: [], sent: null });
    await signInAs("local:a");
    assert.equal(readLocalNote(), null);
  });

  it("stays open until the finished recording's inputs are saved", async () => {
    const key = await recordOffline();
    let release!: () => void;
    const gate = new Promise<void>((resolve) => { release = resolve; });
    let saving = false;
    mock.method(outbox, "putJob", async (j: OutJob) => {
      if (j.step === "chunks") { saving = true; await gate; }
      jobs.set(j.key, structuredClone(j));
      return j.key;
    });
    pending.push(stopRecording());
    await until(() => saving);
    assert.equal(closeState(), "recording");
    release();
    await until(() => jobs.get(key)?.step === "chunks");
    assert.equal(closeState(), "free");
  });

  it("stays open until the selected upload is stored on this device", async () => {
    online = true;
    const file = new File([AUDIO], "demo.webm", { type: "audio/webm" });
    let releaseStore!: () => void;
    let releaseSend!: () => void;
    const storing = new Promise<void>((resolve) => { releaseStore = resolve; });
    const sending = new Promise<void>((resolve) => { releaseSend = resolve; });
    let saving = false;
    let uploaded = false;
    mock.method(outbox, "putJob", async (j: OutJob) => {
      if (j.step === "upload") {
        saving = true;
        await storing;
      }
      jobs.set(j.key, structuredClone(j));
      return j.key;
    });
    const fetch = globalThis.fetch;
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      if (url.startsWith("/api/meetings/upload?")) {
        uploaded = true;
        await sending;
      }
      return fetch(url, init);
    });
    onFileChosen(file);
    const upload = uploadAndMake({ force_short: true, shortConfirmed: true });
    pending.push(upload);
    try {
      await until(() => saving);
      assert.equal(closeState(), "unstored");
      assert.equal(uploaded, false);
      releaseStore();
      await until(() => uploaded);
      assert.equal(closeState(), "free");
    } finally {
      releaseStore();
      releaseSend();
      await upload;
      onFileChosen(null);
    }
  });

  const audioFile = () => new File([AUDIO], "demo.webm", { type: "audio/webm" });
  const uploadsSent = () => posts.filter((p) => p.path.endsWith("/upload"));

  async function openTeamPage() {
    asProductPage(true);
    online = true;
    liveStore.set({ link: "up" });
    await signInAs("local:a");
    let signedIn = true;
    const answer = globalThis.fetch;
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      if (!signedIn) return Response.json({ ok: false }, { status: 401 });
      if (url.includes("device-profile")) return Response.json({ principal: "a".repeat(64) });
      return answer(url, init);
    });
    assert.equal(await recordingGate(), "ok");
    return {
      signOut: () => { signedIn = false; },
      signBackIn: () => { signedIn = true; setPageAccount("confirmed"); },
    };
  }

  type PageOf = (name: string) => Promise<void>;
  const teamPage: PageOf = (name) => signInAs(`local:${name}`);
  const soloPage: PageOf = async (name) => {
    await bindNote(null, []);
    config.userEmail = name;
    await bindLocal();
  };

  async function openPageWithoutProfile(openAs: PageOf, startReply?: Promise<void>) {
    asProductPage(true);
    online = true;
    liveStore.set({ link: "up" });
    localStorage.removeItem("realminute:device-recording-principal");
    storeJobsIn(() => jobs);
    mock.method(outbox, "jobs", readStored.jobs);
    mock.method(outbox, "others", readStored.others);
    await openAs("a");
    const answer = globalThis.fetch;
    const server = { down: true };
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      if (server.down && url.includes("device-profile")) return Response.json({ ok: false }, { status: 503 });
      if (server.down && /\/(chunk|discard)\b/.test(url)) throw new TypeError("Synthetic lost connection");
      const reply = await answer(url, init);
      if (url.endsWith("/start")) await startReply;
      return reply;
    });
    return server;
  }

  const kept = async () => ({
    own: (await outbox.jobs()).map((j) => j.step), others: (await outbox.others()).map((j) => j.step),
  });

  for (const [server, openAs] of [["team", teamPage], ["single-account", soloPage]] as const) {
    it(`keeps a recording started on a ${server} server while the account check fails for its account only`, async () => {
      const connection = await openPageWithoutProfile(openAs);
      await startRecording();
      assert.equal(flowStore.get().isRecording, true);
      await until(() => chunks.size > 0 && jobs.size === 1);
      assert.deepEqual(await kept(), { own: ["recording"], others: [] });
      await openAs("b");
      assert.deepEqual(await kept(), { own: [], others: ["recording"] });
      await openAs("a");
      connection.down = false;
      await stopRecording();
      await until(() => jobs.size === 0 && chunks.size === 0);
      assert.equal(posts.filter((p) => p.path.endsWith("/stop")).length, 1);
    });

    it(`keeps a recording cancelled while it starts on a ${server} server for its account only`, async () => {
      let reply!: () => void;
      const connection = await openPageWithoutProfile(openAs, new Promise<void>((resolve) => { reply = resolve; }));
      const start = startRecording();
      await until(() => posts.some((p) => p.path.endsWith("/start") && !p.body?.prepare));
      await cancelRecording();
      reply();
      await start;
      assert.deepEqual(await kept(), { own: ["discard"], others: [] });
      await openAs("b");
      assert.deepEqual(await kept(), { own: [], others: ["discard"] });
      await openAs("a");
      connection.down = false;
      await until(() => jobs.size === 0);
      assert.equal(posts.filter((p) => p.path.endsWith("/discard")).length, 1);
    });
  }

  for (const [when, record] of [
    ["from the start", recordOffline],
    ["while it records", async () => {
      online = true;
      liveStore.set({ link: "up" });
      await startRecording();
      await until(() => chunks.size > 0 && jobs.size === 1);
      const [key] = jobs.keys();
      online = false;
      liveStore.set({ link: "down" });
      FakeRecorder.last!.ondataavailable?.({ data: new Blob([AUDIO]) });
      await until(() => chunks.size === 2);
      return key;
    }],
  ] as const) {
    it(`lets someone sign out and keeps the recording when the server is down ${when}`, async () => {
      const key = await record();
      pending.push(stopRecording());
      await until(() => ["stop", "chunks"].includes(jobs.get(key)!.step));
      for (let i = 0; i < 40 && closeState() !== "free"; i++) await tick();
      assert.equal(closeState(), "free", "every chunk is stored on the device");
      const stored = [...chunks.keys()];

      assert.deepEqual({ blocked: logoutBlocked(), note: noteUnsaved() }, { blocked: false, note: { info: false, memo: false } });
      assert.equal(jobs.has(key), true);
      assert.deepEqual([...chunks.keys()], stored);
    });
  }

  it("leaves the next account no pointer to the meeting that was open", () => {
    localStorage.setItem("ax-meetings-prepared-session", "prepared-by-alice");
    localStorage.setItem("ax-meetings-last-session", "last-of-alice");
    forgetOpenMeeting();
    assert.deepEqual([localStorage.getItem("ax-meetings-prepared-session"), localStorage.getItem("ax-meetings-last-session")], [null, null]);
  });

  it("lets someone who only chose a file sign out", async () => {
    onFileChosen(audioFile());
    assert.equal(closeState(), "free");
    assert.equal(logoutBlocked(), false);
    onFileChosen(null);
  });

  it("keeps a file started as the sign-in ended for its account and sends it once", async () => {
    const page = await openTeamPage();
    await typeTitle("words of the first account");
    onFileChosen(audioFile());
    page.signOut();
    pending.push(uploadAndMake({ force_short: true, shortConfirmed: true }));
    await until(() => jobs.size === 1);
    assert.equal([...jobs.values()][0].account, "a".repeat(64));
    assert.equal(closeState(), "free", "the cover may leave once the file is stored");
    await tick();
    assert.equal(uploadsSent().length, 0);
    page.signBackIn();
    await until(() => jobs.size === 0);
    assert.equal(uploadsSent().length, 1);
    assert.equal(leftNotes(new Set()).length, 0);
  });

  it("holds a started file whose storing fails, retries it, and lets the person give it up", async () => {
    const page = await openTeamPage();
    await typeTitle("words of the first account");
    let stores = false;
    let tries = 0;
    mock.method(outbox, "putJob", async (j: OutJob) => {
      tries++;
      if (!stores) return undefined;
      jobs.set(j.key, structuredClone(j));
      return j.key;
    });
    onFileChosen(audioFile());
    page.signOut();
    pending.push(uploadAndMake({ force_short: true, shortConfirmed: true }));
    await until(() => tries > 0);
    await tick();
    assert.equal(closeState(), "unstored");
    assert.equal(startedUploadUndelivered(), true);
    stores = true;
    await until(() => closeState() === "free");
    assert.equal(jobs.size, 1);
    assert.equal(uploadsSent().length, 0);

    stores = false;
    onFileChosen(audioFile());
    flowStore.set({ uploadDisabled: false });
    const before = tries;
    pending.push(uploadAndMake({ force_short: true, shortConfirmed: true }));
    await until(() => tries > before);
    assert.equal(closeState(), "unstored");
    giveUpStartedUpload();
    assert.equal(closeState(), "free");
    assert.equal(uploadsSent().length, 0);
    page.signBackIn();
  });

  it("releases the note when the recording is cancelled", async () => {
    const key = await recordOffline();
    await typeTitle("kept words");
    pending.push(cancelRecording());
    await until(() => !jobs.has(key));
    assert.equal(readLocalNote()?.owner, undefined);
    assert.equal(readLocalNote()?.info.title, "kept words");
  });

  it("leaves no blank note behind when an untouched recording is cancelled", async () => {
    const key = await recordOffline();
    pending.push(cancelRecording());
    await until(() => !jobs.has(key));
    assert.equal(localNoteStore.get().active, false);
  });

  for (const [who, prepare] of [["a signed-in", async () => {}], ["a temporary", signOutOffline]] as const) {
    it(`leaves a screen with the recording bar after ${who} recording is cancelled untouched`, async () => {
      await prepare();
      const key = await recordOffline();
      await openLocal();
      pending.push(cancelRecording());
      await until(() => !jobs.has(key) && reg.flow!.device().at === "none");
      const { viewSid, localView } = pastStore.get();
      assert.equal(dockShown(reg.flow!.device(), viewOf(viewSid, localView)), true);
    });
  }

  it("keeps a new blank note open when an earlier recording finishes behind it", async () => {
    jobs.set("earlier", {
      key: "earlier", origin: "recording", sid: null, step: "chunks", produced: 1, elapsedSec: 600,
      stopBody: {}, forceShort: false, extraPaths: [], attachments: [], updatedAt: 0, noteKey: "meeting",
      devicePrincipal: "a".repeat(64), deviceStart: { device_recording_key: "earlier" },
    });
    chunks.set("earlier:0", { sid: "earlier", seq: 0, blob: new Blob([AUDIO]) });
    await openLocal();
    assert.equal(localNoteStore.get().active, false);
    online = true;
    liveStore.set({ link: "up" });
    resumeDeviceJobs();
    await until(() => !jobs.has("earlier"));
    assert.equal(pastStore.get().localView, true);
  });

  it("stays on the note when a cancelled recording leaves words on it", async () => {
    const key = await recordOffline();
    await openLocal();
    await typeTitle("kept words");
    pending.push(cancelRecording());
    await until(() => !jobs.has(key));
    await tick();
    assert.equal(pastStore.get().localView, true);
  });

  it("reports what closing the window would interrupt", async () => {
    assert.equal(closeState(), "free");
    const key = await recordOffline();
    assert.equal(closeState(), "recording");
    pending.push(stopRecording());
    assert.equal(closeState(), "recording", "the last piece is not in yet");
    await until(() => jobs.get(key)?.step === "chunks");
    assert.equal(closeState(), "free", "audio stored on the device survives closing");
  });

  it("reports audio that only the window holds", async () => {
    storeFails = true;
    online = true;
    liveStore.set({ link: "up" });
    mock.method(globalThis, "fetch", async (url: string) => {
      if (url.includes("/chunk")) throw new TypeError("offline");
      return Response.json({ ok: true, session_id: "meeting-unstored" });
    });
    localStorage.removeItem("realminute:device-recording-principal");
    await startRecording();
    await until(() => flowStore.get().storeFailed);
    pending.push(stopRecording());
    await until(() => !flowStore.get().isRecording);
    await tick();
    assert.equal(closeState(), "unstored");
  });
});
