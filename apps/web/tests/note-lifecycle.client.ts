// Real stores generate requests and frames; the receiver controls only delivery.
import assert from "node:assert/strict";
import { noteHttp } from "./note-http.ts";
const [origin, sid, mode, kind] = process.argv.slice(2);
const nativeFetch = globalThis.fetch;
const timers = new Map<number, () => void>();
const timerDelays = new Map<number, number>();
const storage = new Map<string, string>();
let timer = 0;
const tick = () => new Promise<void>((done) => setImmediate(done));
class Socket {
  static OPEN = 1;
  static CONNECTING = 0;
  static current: Socket;
  readyState = 1;
  onopen: (() => void) | null = null;
  onmessage: ((event: { data: string }) => void) | null = null;
  sent: Record<string, any>[] = [];
  constructor() { Socket.current = this; }
  send(data: string) { this.sent.push(JSON.parse(data)); }
  emit(message: Record<string, unknown>) { this.onmessage?.({ data: JSON.stringify(message) }); }
}
for (const [key, value] of Object.entries({
  window: { setTimeout: (fn: () => void, ms = 0) => { timers.set(++timer, fn); timerDelays.set(timer, ms); return timer; }, clearTimeout: (id: number) => timers.delete(id), setInterval: () => 0, clearInterval() {}, addEventListener() {} },
  document: { activeElement: null, getElementById: () => null, addEventListener() {} },
  location: { protocol: "http:", host: new URL(origin).host, hash: "" },
  history: { replaceState() {} },
  sessionStorage: { getItem: (key: string) => storage.get(key) ?? null, setItem: (key: string, value: string) => storage.set(key, value), removeItem: (key: string) => storage.delete(key) },
  localStorage: { getItem: (key: string) => storage.get(key) ?? null, setItem: (key: string, value: string) => storage.set(key, value), removeItem: (key: string) => storage.delete(key) },
  WebSocket: Socket, HTMLTextAreaElement: class {},
})) Object.defineProperty(globalThis, key, { configurable: true, value });
let rejectedReplies: Promise<void> | null = null;
let holdInputs: (() => Promise<void>) | null = null;
const http = noteHttp(nativeFetch, origin, async (response, path) => {
  if (path.endsWith("/memo") && (response.status === 404 || response.status === 412)) await rejectedReplies;
  if (path.endsWith("/inputs")) await holdInputs?.();
});
globalThis.fetch = http.fetch;
async function request(path: string, body?: unknown) {
  const response = await nativeFetch(new URL(path, origin), body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json", "X-Requested-With": "XMLHttpRequest" }, body: JSON.stringify(body),
  });
  const data = await response.json();
  assert.equal(response.status, 200, JSON.stringify(data));
  return data;
}
const control = (action: string, body = {}) => request(`/__test__/${action}`, body);
// A meeting that is still recording cannot be deleted from another screen (#473); the recorder's
// own cancel is the path that moves it to the trash, keeping its recording status.
const trashRecording = (sid: string) => request("/api/meetings/discard", { session_id: sid });
async function settle() {
  await http.settle();
}
async function flushTimers() {
  const callbacks = [...timers.values()]; timers.clear();
  for (const callback of callbacks) callback();
  await tick();
}
async function relay(viewer = "old", deliver = true) {
  const outgoing = Socket.current.sent.splice(0);
  const result = await control("frames", { viewer, frames: outgoing });
  if (deliver) for (const frame of result.frames) Socket.current.emit(frame);
  return { outgoing, frames: result.frames as Record<string, any>[] };
}
const notes = await import("../src/features/note/note-store.ts");
// TtlCache captures its clock at construction; expiration needs no real wait.
let cacheNow = Date.now();
const systemNow = Date.now;
let past: typeof import("../src/features/past/past-store.ts");
try {
  Date.now = () => cacheNow;
  past = await import("../src/features/past/past-store.ts");
} finally { Date.now = systemNow; }
const { reg } = await import("../src/registry.ts");
const live = await import("../src/lib/live.ts");
const core = await import("../src/features/note/memo-core.ts");
const { bucketOf } = await import("../src/lib/policy.ts");
reg.flow = {} as typeof reg.flow;
reg.wsPast = { sid: () => sid, bind() {}, reveal() {}, hide() {}, onStageChange() {}, refreshChat: async () => {}, refreshDoc: async () => {}, refreshWikiStatus: async () => {} };
notes.onNoteSaved((s) => { if (s) past.patchSession(s); });
live.startLive(); Socket.current.onopen?.();
const initial = (await request(`/api/meetings/session?id=${sid}`)).session;
const savedInputs = await request(`/api/meetings/inputs?session_id=${sid}`);

if (mode === "notice" || mode === "notice-device") {
  const [phase, choice, contract] = kind.split(":");
  const fields = { title: "Editable example title", agenda: "Editable example agenda\nExample next steps",
    meetingPurpose: "cooperation", participantsText: "Editable example guest" };
  const notice = async () => {
    const { notices } = await control("notices", { sid, legacy: contract === "legacy" });
    const message = notices.at(-1);
    assert.equal(message.session.session_id, sid);
    assert.equal(typeof message.session.note_revision, contract === "legacy" ? "undefined" : "string");
    return message; // Unmodified bytes decoded from the actual producer's Conn.
  };
  const memoWrites = () => [...http.requests].filter((r) => r.path.endsWith("/memo"));
  let deletedRevision: string;
  let writeRevision: string;
  let otherSid: string | undefined;
  if (mode === "notice-device") {
    await request("/api/meetings/delete", { session_id: sid, confirm_title: initial.title });
    const firstNotice = await notice();
    const restored = await request("/api/meetings/restore", { session_id: sid });
    const prepared = await import("../src/features/new/prepared.ts");
    const { flowStore } = await import("../src/features/new/flow-store.ts");
    storage.set("ax-meetings-prepared-session", sid);
    assert.equal(await prepared.restorePrepared(), sid);
    await past.openDetail(sid);
    await notes.bindNote(past.pastStore.get().selected, []);
    assert.equal(notes.noteRevisionFor(sid), restored.session.note_revision);
    Socket.current.emit(firstNotice);
    await settle();
    assert.equal(flowStore.get().preparedSid, sid, "a delayed first deletion cannot detach the restored prepared meeting");
    assert.equal(notes.noteStore.get().sid, sid);
    assert.equal(notes.isNoteFrozen(sid), false);
    assert.equal(notes.retainedNoteCount(sid), 0);
    assert.equal(past.pastStore.get().restoreOffer, null);
    notes.setNoteInfo(fields);
    notes.noteMemo.updateText("b1", "Editable example notice memo");
    await flushTimers(); await settle();
    deletedRevision = writeRevision = notes.noteRevisionFor(sid);
    await request("/api/meetings/delete", { session_id: sid, confirm_title: fields.title });
    Socket.current.emit(await notice());
    await settle();
    assert.equal(flowStore.get().preparedSid, null, "a genuine second deletion still detaches this prepared meeting");
    await request("/api/meetings/restore", { session_id: sid });
  } else if (phase === "prefetched") {
    const { detailCache, prefetchSession, DETAIL_TTL_MS, savedDetailEpoch } = await import("../src/features/past/prefetch.ts");
    const other = await request("/api/meetings/start", { prepare: true, title: "Other example title" });
    otherSid = other.session_id;
    assert.ok(otherSid);
    await past.refreshSessions(true);
    await past.openDetail(sid);
    await notes.bindNote(past.pastStore.get().selected, []);
    await relay(); await relay();
    cacheNow += DETAIL_TTL_MS + 1;
    assert.equal(detailCache.get(sid), undefined, "the actual detail cache has expired");
    const savedEpoch = savedDetailEpoch(sid);
    let enteredOld!: () => void, releaseOld!: () => void, enteredBackground!: () => void, releaseBackground!: () => void;
    const oldEntered = new Promise<void>((done) => { enteredOld = done; });
    const oldGate = new Promise<void>((done) => { releaseOld = done; });
    const backgroundEntered = new Promise<void>((done) => { enteredBackground = done; });
    const backgroundGate = new Promise<void>((done) => { releaseBackground = done; });
    const fetchBefore = globalThis.fetch;
    let old = true, background = false;
    globalThis.fetch = (async (url: string | URL | Request, init?: RequestInit) => {
      const target = new URL(String(url), origin);
      const detail = target.pathname.endsWith("/session") && target.searchParams.get("id") === sid;
      if (detail && background) {
        background = false;
        enteredBackground();
        await backgroundGate; // The authoritative lookup will occur after the second deletion.
      }
      const response = await fetchBefore(url, init);
      if (detail && old) {
        old = false;
        assert.equal((await response.clone().json()).session.note_revision, initial.note_revision);
        enteredOld();
        await oldGate; // Hold the real prefetch's old response, not a fabricated cache entry.
      }
      return response;
    }) as typeof fetch;
    try {
      prefetchSession(initial);
      await oldEntered;
      notes.setNoteInfo({ agenda: "First retained example agenda", meetingPurpose: "progress" });
      notes.noteMemo.updateText("b1", "First retained example prefetch memo");
      const firstDraft = notes.noteStore.get();
      await relay();
      await request("/api/meetings/delete", { session_id: sid, confirm_title: initial.title });
      const firstNotice = await notice();
      Socket.current.emit(firstNotice);
      await past.restoreSession(sid);
      deletedRevision = past.pastStore.get().selected!.note_revision!;
      assert.ok(deletedRevision);
      assert.deepEqual(past.pastStore.get().restoreOffer?.blocks, firstDraft.blocks);
      assert.equal(notes.retainedNoteCount(sid), 1, "the first choice stays pending");
      await past.openDetail(otherSid);
      await notes.bindNote(past.pastStore.get().selected, []);
      await relay(); await relay(); await settle();
      assert.equal(notes.noteStore.get().sid, otherSid);
      assert.equal(savedDetailEpoch(sid), savedEpoch, "restoration was not an information-save acknowledgment");
      releaseOld();
      await tick(); await settle();
      assert.equal(detailCache.get(sid)?.note_revision, deletedRevision, "the delayed R0 prefetch cannot replace cached R1");
      assert.equal(memoWrites().length, 0);
      background = true;
      await past.openDetail(sid);
      await backgroundEntered;
      await notes.bindNote(past.pastStore.get().selected, []);
      assert.equal(past.pastStore.get().selected?.note_revision, deletedRevision);
      assert.deepEqual(past.pastStore.get().restoreOffer?.blocks, firstDraft.blocks);
      assert.equal(notes.isNoteFrozen(sid), false);
      assert.ok(!Socket.current.sent.some((frame) => frame.t === "edit.join" && frame.sid === sid), "the pending choice prevents a room join from compensating");
      notes.setNoteInfo({ title: "Second retained example title", agenda: "Second retained example agenda", meetingPurpose: "advisory", participantsText: "Second retained example guest" });
      notes.noteMemo.updateText("b1", "Second retained example prefetch memo");
      const secondDraft = notes.noteStore.get();
      await request("/api/meetings/delete", { session_id: sid, confirm_title: initial.title });
      const secondNotice = await notice();
      assert.equal(secondNotice.session.note_revision, deletedRevision);
      Socket.current.emit(secondNotice);
      // These are synchronous notice assertions, before lookup delivery, timers or room relays.
      assert.equal(notes.isNoteFrozen(sid), true);
      assert.equal(bucketOf(past.pastStore.get().selected), "deleted");
      assert.equal(past.pastStore.get().trashedSid, sid);
      assert.equal(past.pastStore.get().viewSid, sid);
      assert.equal(past.pastStore.get().total, 1);
      assert.equal(past.pastStore.get().listStatus, "총 1건 중 1건 표시");
      assert.deepEqual(past.pastStore.get().sessions.map((s) => s.session_id), [otherSid]);
      assert.deepEqual(notes.retainedNote(sid)?.info, secondDraft.info);
      assert.deepEqual(notes.retainedNote(sid)?.blocks, secondDraft.blocks);
      assert.equal(notes.retainedNoteCount(sid), 2, "both the new draft and earlier unchosen offer survive");
      assert.equal(memoWrites().length, 0, "no failed save can compensate for a lost deletion notice");
      releaseBackground();
      await settle();
      assert.equal([...http.requests].filter((r) => r.path.endsWith("/session")).at(-1)?.status, 404);
      assert.equal(notes.isNoteFrozen(sid), true);
      assert.equal(detailCache.get(sid), undefined);
      await past.restoreSession(sid);
      assert.deepEqual(past.pastStore.get().restoreOffer?.blocks, secondDraft.blocks);
      if (choice === "accept") past.acceptRestoreOffer();
      else past.dismissRestoreOffer();
      assert.deepEqual(past.pastStore.get().restoreOffer?.blocks, firstDraft.blocks, "choosing the newest copy preserves the earlier choice");
      past.dismissRestoreOffer();
      await flushTimers(); await settle();
      assert.equal(notes.retainedNoteCount(sid), 0);
      assert.equal((await request(`/api/meetings/session?id=${sid}`)).session.meeting_purpose,
        choice === "accept" ? "advisory" : initial.meeting_purpose, "the explicit choice persists before a different future purpose is edited");
      writeRevision = past.pastStore.get().selected!.note_revision!;
      assert.notEqual(writeRevision, deletedRevision);
      const epoch = notes.noteDeletionEpoch(sid);
      Socket.current.emit(firstNotice); Socket.current.emit(secondNotice);
      assert.equal(notes.noteDeletionEpoch(sid), epoch);
      assert.equal(notes.isNoteFrozen(sid), false);
      notes.setNoteInfo(fields);
      notes.noteMemo.updateText(notes.noteStore.get().blocks[0]?.id ?? "b1", "Editable example notice memo");
      await flushTimers(); await settle();
      assert.equal((await request(`/api/meetings/session?id=${otherSid}`)).session.title, other.session.title);
    } finally {
      releaseOld(); releaseBackground();
      globalThis.fetch = fetchBefore;
    }
  } else if (phase === "reopened") {
    const other = await request("/api/meetings/start", { prepare: true, title: "Other example title" });
    otherSid = other.session_id;
    assert.ok(otherSid);
    await past.refreshSessions(true);
    await past.openDetail(sid);
    await notes.bindNote(past.pastStore.get().selected, []);
    await relay(); await relay();
    await past.openDetail(otherSid);
    await notes.bindNote(past.pastStore.get().selected, []);
    await relay(); await relay(); await settle();
    assert.equal(notes.noteStore.get().sid, otherSid, "A has fully left before its peer lifecycle changes");
    assert.equal(memoWrites().length, 0, "there are no pending A departure writes");
    const otherNote = notes.noteStore.get();
    await request("/api/meetings/delete", { session_id: sid, confirm_title: initial.title });
    const firstNotice = await notice();
    Socket.current.emit(firstNotice);
    await settle();
    assert.deepEqual(notes.noteStore.get(), otherNote, "unselected deletion leaves B alone");
    assert.equal(notes.isNoteFrozen(sid), false, "unbound A has no frozen copy to force a restore reload");
    assert.equal(notes.retainedNoteCount(sid), 0);
    assert.equal(past.pastStore.get().trashedSid, null);
    assert.equal(past.pastStore.get().total, 1);
    const peerRestore = await request("/api/meetings/restore", { session_id: sid });
    deletedRevision = peerRestore.session.note_revision;
    assert.ok(deletedRevision);
    await past.refreshSessions(true);
    await past.openDetail(sid);
    await notes.bindNote(past.pastStore.get().selected, []);
    await relay(); await relay(); await settle();
    assert.equal(past.pastStore.get().selected?.note_revision, deletedRevision);
    assert.equal(notes.noteStore.get().sid, sid);
    assert.equal(notes.isNoteFrozen(sid), false);
    assert.equal(past.pastStore.get().restoreOffer, null, "freshly reopening A needs no retained-copy reload");
    assert.equal(past.pastStore.get().total, 2);
    notes.setNoteInfo({ title: "Retained example title", agenda: "Retained example agenda", meetingPurpose: "progress", participantsText: "Retained example guest" });
    notes.noteMemo.updateText("b1", "Retained example notice memo");
    const retained = notes.noteStore.get();
    await relay(); // Real shared updates arrive, but the HTTP debounce has not fired.
    await request("/api/meetings/delete", { session_id: sid, confirm_title: initial.title });
    const secondNotice = await notice();
    assert.equal(secondNotice.session.note_revision, deletedRevision);
    Socket.current.emit(secondNotice);
    // Assert directly on notice delivery, before any failed save could repair the UI.
    assert.equal(notes.isNoteFrozen(sid), true);
    assert.equal(past.pastStore.get().viewSid, sid);
    assert.equal(past.pastStore.get().selected?.session_id, sid);
    assert.equal(bucketOf(past.pastStore.get().selected), "deleted");
    assert.equal(past.pastStore.get().trashedSid, sid, "the open note shows its restore banner");
    assert.equal(past.pastStore.get().total, 1);
    assert.deepEqual(past.pastStore.get().sessions.map((s) => s.session_id), [otherSid]);
    assert.deepEqual(notes.retainedNote(sid)?.info, retained.info);
    assert.deepEqual(notes.retainedNote(sid)?.blocks, retained.blocks);
    await flushTimers(); await settle();
    assert.equal(memoWrites().length, 0, "the notice freezes both information and memo before either saver runs");
    await past.restoreSession(sid);
    assert.deepEqual(past.pastStore.get().restoreOffer?.info, {
      title: retained.info.title, agenda: retained.info.agenda,
      meetingPurpose: retained.info.meetingPurpose, participantsText: retained.info.participantsText,
    });
    assert.deepEqual(past.pastStore.get().restoreOffer?.blocks, retained.blocks);
    if (choice === "accept") past.acceptRestoreOffer();
    else past.dismissRestoreOffer();
    await flushTimers(); await settle();
    const opened = notes.noteStore.get(), epoch = notes.noteDeletionEpoch(sid);
    Socket.current.emit(firstNotice); Socket.current.emit(secondNotice);
    await settle();
    assert.deepEqual(notes.noteStore.get(), opened, "neither retired deletion can relock the new copy");
    assert.equal(notes.noteDeletionEpoch(sid), epoch);
    assert.equal(notes.isNoteFrozen(sid), false);
    assert.equal(past.pastStore.get().restoreOffer, null);
    assert.equal(notes.retainedNoteCount(sid), 0);
    assert.equal(past.pastStore.get().trashedSid, null);
    assert.equal(past.pastStore.get().total, 2);
    writeRevision = past.pastStore.get().selected!.note_revision!;
    assert.notEqual(writeRevision, deletedRevision);
    notes.setNoteInfo(fields);
    notes.noteMemo.updateText(notes.noteStore.get().blocks[0]?.id ?? "b1", "Editable example notice memo");
    await flushTimers(); await settle();
    assert.equal((await request(`/api/meetings/session?id=${otherSid}`)).session.title, other.session.title);
  } else {
    await past.refreshSessions(true);
    await past.openDetail(sid);
    await notes.bindNote(past.pastStore.get().selected, []);
    notes.setNoteInfo({ title: "Retained example title", agenda: "Retained example agenda", meetingPurpose: "progress", participantsText: "Retained example guest" });
    notes.noteMemo.updateText("b1", "Retained example notice memo");
    past.openDeleteDialog(sid, initial.title);
    await past.onDeleteConfirm();
    const firstNotice = await notice();
    assert.equal(memoWrites().length, 0);
    let entered!: () => void, release!: () => void;
    const entering = new Promise<void>((done) => { entered = done; });
    const gate = new Promise<void>((done) => { release = done; });
    if (phase !== "restored") holdInputs = async () => { holdInputs = null; entered(); await gate; };
    const restoring = past.restoreSession(sid);
    if (phase !== "restored") {
      await entering;
      const epoch = notes.noteDeletionEpoch(sid);
      Socket.current.emit(firstNotice);
      await http.settle(new Set([...http.requests].filter((r) => r.path.endsWith("/inputs"))));
      assert.equal(notes.noteDeletionEpoch(sid), epoch, "the first notice cannot invalidate the new incarnation's pending inputs read");
      assert.equal(notes.isNoteFrozen(sid), true, "the original saved-inputs read still owns the restore lock");
      if (phase === "second") {
        deletedRevision = (await request(`/api/meetings/session?id=${sid}`)).session.note_revision;
        await request("/api/meetings/delete", { session_id: sid, confirm_title: initial.title });
        Socket.current.emit(await notice());
        await http.settle(new Set([...http.requests].filter((r) => r.path.endsWith("/inputs"))));
        assert.ok(notes.noteDeletionEpoch(sid) > epoch, "a genuine second deletion invalidates the pending read");
      }
      release();
    }
    await restoring;
    if (phase === "second") {
      assert.equal(notes.isNoteFrozen(sid), true);
      assert.equal(bucketOf(past.pastStore.get().selected), "deleted");
      assert.equal(past.pastStore.get().total, 0);
      await past.restoreSession(sid);
    }
    assert.equal(notes.isNoteFrozen(sid), false);
    assert.equal(past.pastStore.get().restoreOffer?.sid, sid);
    if (choice === "accept") past.acceptRestoreOffer();
    else past.dismissRestoreOffer();
    await flushTimers(); await settle();
    const opened = notes.noteStore.get(), epoch = notes.noteDeletionEpoch(sid);
    if (phase === "restored") { Socket.current.emit(firstNotice); await settle(); }
    assert.deepEqual(notes.noteStore.get(), opened);
    assert.equal(notes.noteDeletionEpoch(sid), epoch);
    assert.equal(notes.isNoteFrozen(sid), false);
    assert.equal(past.pastStore.get().restoreOffer, null);
    assert.equal(notes.retainedNoteCount(sid), 0, "a finished choice cannot be revived by the original notice");
    assert.equal(past.pastStore.get().viewSid, sid);
    assert.equal(past.pastStore.get().selected?.session_id, sid);
    assert.notEqual(bucketOf(past.pastStore.get().selected), "deleted");
    assert.equal(past.pastStore.get().total, 1);
    assert.equal(past.pastStore.get().sessions[0]?.session_id, sid);
    writeRevision = past.pastStore.get().selected!.note_revision!;
    notes.setNoteInfo(fields);
    notes.noteMemo.updateText(notes.noteStore.get().blocks[0]?.id ?? "b1", "Editable example notice memo");
    await flushTimers(); await settle();
    if (phase !== "second") {
      deletedRevision = writeRevision;
      notes.setNoteInfo({ title: "Second example unsaved title" });
      notes.noteMemo.updateText("b1", "Second example unsaved memo");
      await request("/api/meetings/delete", { session_id: sid, confirm_title: fields.title });
      Socket.current.emit(await notice());
      await settle();
      assert.equal(notes.isNoteFrozen(sid), true);
      assert.equal(bucketOf(past.pastStore.get().selected), "deleted");
      assert.equal(past.pastStore.get().total, 0);
      assert.equal(past.pastStore.get().sessions.length, 0);
      assert.equal(notes.retainedNote(sid)?.info.title, "Second example unsaved title");
      await past.restoreSession(sid);
      past.dismissRestoreOffer();
    }
  }
  const final = (await request(`/api/meetings/session?id=${sid}`)).session;
  assert.equal(final.title, fields.title);
  assert.equal((await request(`/api/meetings/inputs?session_id=${sid}`)).memo_blocks[0].text, "Editable example notice memo");
  assert.equal(memoWrites().length, choice === "accept" ? 4 : 2, "only explicit choices and future edits can write");
  console.log(JSON.stringify({ deleted_revision: deletedRevision!, write_revision: writeRevision!, title: final.title, other_sid: otherSid, mode, kind }));
} else if (mode === "device-detached") {
  const [status, writer, choice] = kind.split(":");
  let releaseReplies!: () => void;
  rejectedReplies = new Promise<void>((done) => { releaseReplies = done; });
  const prepared = await import("../src/features/new/prepared.ts");
  const { flowStore } = await import("../src/features/new/flow-store.ts");
  storage.set("ax-meetings-prepared-session", sid);
  assert.equal(await prepared.restorePrepared(), sid);
  await past.openDetail(sid);
  await notes.bindNote(past.pastStore.get().selected, []);
  assert.equal(notes.noteStore.get().sid, sid, "the prepared meeting is an ordinary bound note");
  const openedRevision = notes.noteRevisionFor(sid);
  await relay("old", false);
  await settle();
  if (writer === "direct") {
    await request("/api/meetings/start", { prepared_session_id: sid, mime_type: "audio/webm" });
    flowStore.set({ isRecording: true, recordingSid: sid }); prepared.setPrepared(null);
  }
  const fields = (label: string) => ({ title: `${label} example title`, participantsText: `${label} example guest`,
    agenda: `${label} example agenda\nExample next steps`, meetingPurpose: "progress" });
  notes.setNoteInfo(fields("Pending"));
  await flushTimers();
  notes.noteMemo.updateText("b1", "Pending example device memo");
  await flushTimers();
  // These later edits must be retained before either response, including all fields.
  notes.setNoteInfo(fields("Latest"));
  notes.noteMemo.updateText("b1", "Latest example device memo");
  const outgoing = { info: { ...notes.noteStore.get().info }, blocks: notes.noteStore.get().blocks.map((b) => ({ ...b })) };
  if (writer === "room") {
    const adopted = await request("/api/meetings/start", { prepared_session_id: sid, mime_type: "audio/webm" });
    Socket.current.emit({ t: "session", session: adopted.session });
    assert.equal(flowStore.get().preparedSid, null, "the real prepared listener observes the other device's adoption");
  } else flowStore.set({ isRecording: false });
  assert.equal(notes.noteStore.get().sid, sid, "the bound note outlives the device's claim on it");
  await control("arrived");
  const oldRequests = new Set(http.requests);
  await control("disconnect");
  Socket.current.emit({ t: "closed" });
  live.liveStore.set({ link: "down" });
  await trashRecording(sid);
  if (status === "404") await control("release"); // Real rejection before restoration; only its response bytes wait.
  if (status === "active") await request("/api/meetings/restore", { session_id: sid }); // Peer restored before this fresh read.
  past.pastStore.set({ filters: { ...past.pastStore.get().filters, status: status === "active" ? "all" : "deleted" } });
  await past.refreshSessions(true);
  assert.equal(past.pastStore.get().sessions[0]?.session_id, sid);
  await past.openDetail(sid);
  if (status === "active") {
    let shown: unknown = null;
    let shownTrash: string | null = null;
    past.pastStore.subscribe(() => {
      const { selected, trashedSid } = past.pastStore.get();
      if (selected === shown && trashedSid === shownTrash) return;
      shown = selected;
      shownTrash = trashedSid;
      const trashed = !!selected && (trashedSid === selected.session_id || bucketOf(selected) === "deleted" || selected.status === "deleted");
      if (trashed) {
        notes.freezeNoteSaves(selected.session_id);
        if (notes.noteStore.get().sid !== selected.session_id) void notes.bindNote(null, []);
        return;
      }
      void notes.bindNote(selected, []);
    });
    await past.openDetail(sid);
    for (let i = 0; i < 100 && !(notes.noteStore.get().loaded && notes.noteStore.get().info.title === initial.title); i++) await new Promise((r) => setTimeout(r, 20));
    assert.equal(notes.noteStore.get().info.title, initial.title, "the restored copy opens while the old incarnation's replies are still held");
  }
  else {
    const { viewSid, selected } = past.pastStore.get();
    assert.equal(viewSid, sid);
    assert.equal(selected?.session_id, sid);
    assert.equal(selected?.status, "recording", "trash rows retain the historical recording status");
    assert.equal(bucketOf(selected), "deleted", "the UI policy makes the selected trash row read-only");
    notes.freezeNoteSaves(sid); // PastNote's real trash effect, before either HTTP response.
    assert.equal(notes.isNoteFrozen(sid), true, "the trash view stops this meeting's writers");
    await notes.bindNote(null, []);
    assert.equal(notes.noteStore.get().sid, null, "the deleted row has no editable note binding");
  }
  assert.deepEqual(notes.retainedNote(sid)?.info, outgoing.info);
  assert.deepEqual(notes.retainedNote(sid)?.blocks, outgoing.blocks);
  assert.equal(notes.retainedNoteCount(sid), 1, "binding and pending requests share one latest snapshot");
  if (status !== "active") await past.restoreSession(sid);
  assert.equal(notes.isNoteFrozen(sid), false);
  assert.equal(notes.noteStore.get().info.title, initial.title);
  assert.equal(notes.noteStore.get().blocks[0].text, savedInputs.memo_blocks[0].text);
  assert.deepEqual(past.pastStore.get().restoreOffer?.info, fields("Latest"));
  assert.deepEqual(past.pastStore.get().restoreOffer?.blocks, outgoing.blocks);
  assert.equal((await request(`/api/meetings/session?id=${sid}`)).session.title, initial.title);
  assert.equal((await request(`/api/meetings/inputs?session_id=${sid}`)).memo_blocks[0].text, savedInputs.memo_blocks[0].text);
  async function settleFresh() {
    await http.settle(oldRequests);
  }
  if (choice === "accept") past.acceptRestoreOffer();
  else past.dismissRestoreOffer();
  await flushTimers(); await settleFresh();
  assert.equal((await request(`/api/meetings/session?id=${sid}`)).session.title,
    choice === "accept" ? outgoing.info.title : initial.title);
  const afterChoice = await request(`/api/meetings/inputs?session_id=${sid}`);
  if (choice === "accept") {
    assert.ok(afterChoice.memo_lines.some((l: { value: { text: string } }) => l.value.text === outgoing.blocks[0].text),
      "the accepted device memo reaches the server lines as a new row");
  } else {
    assert.ok(!afterChoice.memo_lines.some((l: { value: { text: string } }) => l.value.text === outgoing.blocks[0].text));
    assert.equal(afterChoice.memo_blocks[0].text, savedInputs.memo_blocks[0].text);
  }
  const opened = notes.noteStore.get();
  const epoch = notes.noteDeletionEpoch(sid);
  if (status !== "404") await control("release"); // The old operation itself crosses restoration.
  releaseReplies(); await settle();
  assert.equal(openedRevision, initial.note_revision);
  assert.notEqual(notes.noteRevisionFor(sid), openedRevision, "late callbacks never downgrade the restored copy to the outgoing revision");
  assert.equal(notes.noteDeletionEpoch(sid), epoch);
  assert.deepEqual(notes.noteStore.get(), opened, "late device failures cannot touch the newly opened incarnation");
  assert.equal(notes.isNoteFrozen(sid), false);
  assert.equal(past.pastStore.get().trashedSid, null);
  assert.equal(past.pastStore.get().restoreOffer, null, "an explicit choice remains final");
  assert.equal(notes.retainedNoteCount(sid), 0);
  const finalInfo = { ...fields("Editable"), meetingPurpose: "cooperation" };
  const beforeFuture = http.requests.size;
  notes.setNoteInfo(finalInfo);
  notes.noteMemo.updateText(notes.noteStore.get().blocks[0]?.id ?? "b1", "Editable example restored memo");
  await flushTimers(); await settle();
  const future = [...http.requests].slice(beforeFuture).filter((request) => request.path.endsWith("/memo"));
  assert.equal(future.length, 2, "both future savers must actually issue their requests");
  assert.ok(future.every((request) => request.status === 200 && (request.decoded as { ok?: boolean })?.ok === true && !request.pending.size),
    "the real receiver acknowledged both bodies and both API consumers finished decoding");
  assert.ok(future.every((request) => request.revision === past.pastStore.get().selected?.note_revision),
    "future savers own the restored copy rather than the retired device token");
  const final = (await request(`/api/meetings/session?id=${sid}`)).session;
  const inputs = await request(`/api/meetings/inputs?session_id=${sid}`);
  assert.equal(final.title, finalInfo.title);
  assert.equal(final.agenda, finalInfo.agenda);
  assert.equal(final.meeting_purpose, finalInfo.meetingPurpose);
  assert.equal(inputs.participants_text, finalInfo.participantsText);
  assert.equal(inputs.memo_blocks[0].text, "Editable example restored memo");
  await control("restart");
  await notes.bindNote(null, []);
  await past.openDetail(sid); await notes.bindNote(past.pastStore.get().selected, []);
  for (let i = 0; i < 100 && notes.noteStore.get().info.title !== finalInfo.title; i++) await new Promise((r) => setTimeout(r, 20));
  await flushTimers(); await settle();
  assert.equal(notes.noteStore.get().info.title, finalInfo.title);
  assert.equal(notes.noteStore.get().info.participantsText, finalInfo.participantsText);
  assert.equal(notes.noteStore.get().info.agenda, finalInfo.agenda);
  assert.equal(notes.noteStore.get().info.meetingPurpose, finalInfo.meetingPurpose);
  assert.equal(notes.noteStore.get().blocks[0].text, "Editable example restored memo");
  assert.equal(notes.isNoteFrozen(sid), false);
  console.log(JSON.stringify({ revision: final.note_revision, mode, kind }));
} else if (mode === "reconnect") {
  await past.openDetail(sid);
  await notes.bindNote(past.pastStore.get().selected, []);
  const openedRevision = notes.noteRevisionFor(sid);
  assert.equal(openedRevision, initial.note_revision);
  notes.noteMemo.updateText(notes.noteStore.get().blocks[0]?.id ?? "b1", "Unaccepted example reconnect draft");
  const draft = notes.noteStore.get();
  await control("disconnect");
  Socket.current.emit({ t: "closed" });
  await request("/api/meetings/delete", { session_id: sid, confirm_title: initial.title });
  const restored = await request("/api/meetings/restore", { session_id: sid });
  const revision = restored.session.note_revision;
  assert.ok(revision && revision !== openedRevision);
  Socket.current.emit({ t: "hello", sessions: [] }); // No deletion notice reached this viewer.
  await flushTimers(); await settle();
  const stale = [...http.requests].filter((r) => r.path.endsWith("/memo") && r.revision === openedRevision);
  assert.ok(stale.length >= 1, "the captured old revision must reach the real receiver");
  assert.ok(stale.every((r) => r.status === 412), "old incarnation writes are rejected without touching the restored copy");
  const staleMemos = stale.filter((r) => (r.body as { memo_lines?: unknown }).memo_lines !== undefined);
  assert.ok(staleMemos.length >= 1, "the stale memo_lines attempt is visible");
  assert.equal((await request(`/api/meetings/inputs?session_id=${sid}`)).memo_blocks[0].text, savedInputs.memo_blocks[0].text);
  assert.deepEqual(past.pastStore.get().restoreOffer?.blocks, draft.blocks);
  assert.equal(notes.noteStore.get().blocks[0].text, savedInputs.memo_blocks[0].text);

  await past.openDetail(sid);
  await notes.bindNote(past.pastStore.get().selected, []);
  assert.equal(notes.noteRevisionFor(sid), revision, "the fresh writer owns the restored copy");
  assert.equal(notes.noteStore.get().blocks[0].text, savedInputs.memo_blocks[0].text);
  const freshId = notes.noteStore.get().blocks[0]?.id ?? "b1";
  notes.noteMemo.updateText(freshId, "Saved example memo with fresh edit");
  await flushTimers(); await settle();
  const freshInputs = await request(`/api/meetings/inputs?session_id=${sid}`);
  assert.ok(freshInputs.memo_lines.some((l: { value: { text: string } }) => l.value.text === "Saved example memo with fresh edit"),
    "the fresh writer saves through HTTP CAS");
  assert.ok(past.pastStore.get().restoreOffer, "the old viewer has not chosen yet");
  await settle();
  assert.equal(notes.noteRevisionFor(sid), revision, "late callbacks never downgrade the restored copy");
  assert.equal(notes.noteStore.get().blocks[0].text, "Saved example memo with fresh edit");
  if (kind === "accept") {
    past.acceptRestoreOffer(); await flushTimers(); await settle();
    const accepted = await request(`/api/meetings/inputs?session_id=${sid}`);
    assert.ok(accepted.memo_lines.some((l: { value: { text: string } }) => l.value.text === draft.blocks[0].text),
      "the explicit choice persists as a new row");
  } else {
    past.dismissRestoreOffer(); await settle();
    const kept = await request(`/api/meetings/inputs?session_id=${sid}`);
    assert.ok(kept.memo_lines.some((l: { value: { text: string } }) => l.value.text === "Saved example memo with fresh edit"));
    assert.ok(!kept.memo_lines.some((l: { value: { text: string } }) => l.value.text === "Unaccepted example reconnect draft"),
      "dismissing leaves the fresh copy without the old draft");
  }
  console.log(JSON.stringify({ revision, mode, kind }));
} else {
  const prepared = await import("../src/features/new/prepared.ts");
  const { flowStore } = await import("../src/features/new/flow-store.ts");
  storage.set("ax-meetings-prepared-session", sid); // Device 1's persisted pointer after page closure.
  const open = async () => {
    await past.openDetail(sid);
    await notes.bindNote(past.pastStore.get().selected, []);
  };
  assert.equal(await prepared.restorePrepared(), sid);
  await open();
  const revision = notes.noteRevisionFor(sid);
  if (mode === "device-draft") {
    const closedInfo = { title: "Retained example closed-page title", agenda: initial.agenda, meetingPurpose: initial.meeting_purpose,
      participantsText: savedInputs.participants_text, venue: initial.venue ?? "", projectValue: "", projectEtc: "", authorModel: initial.author_model ?? "spark" };
    notes.retainMemoLines(sid, [{ id: "b1", text: "Retained example closed-page memo" }]);
    notes.retainNoteInfo(sid, { ...notes.noteStore.get().info, ...closedInfo }, { title: closedInfo.title });
    await notes.bindNote(null, []);
    await open();
    await settle();
    assert.equal(revision, initial.note_revision);
    assert.equal(notes.noteStore.get().info.title, initial.title);
    assert.equal(past.pastStore.get().restoreOffer?.info?.title, "Retained example closed-page title");
    assert.equal(notes.noteStore.get().blocks[0].text, savedInputs.memo_blocks[0].text, "the saved copy shows while the retained choice is pending");
    await flushTimers(); await settle();
    assert.equal((await request(`/api/meetings/inputs?session_id=${sid}`)).memo_blocks[0].text, savedInputs.memo_blocks[0].text);
    assert.equal((await request(`/api/meetings/session?id=${sid}`)).session.title, initial.title);
    if (kind === "accept") past.acceptRestoreOffer(); else past.dismissRestoreOffer();
    await flushTimers(); await settle();
    await notes.bindNote(null, []);
    await open();
    await settle();
    if (kind === "accept") {
      past.acceptRestoreOffer();
      await flushTimers(); await settle();
    } else {
      past.dismissRestoreOffer();
      await settle();
    }
    const draftInputs = await request(`/api/meetings/inputs?session_id=${sid}`);
    if (kind === "accept") {
      assert.ok(draftInputs.memo_lines.some((l: { value: { text: string } }) => l.value.text === "Retained example closed-page memo"),
        "the accepted closed-page memo reaches the server lines");
    } else {
      assert.ok(!draftInputs.memo_lines.some((l: { value: { text: string } }) => l.value.text === "Retained example closed-page memo"));
      assert.equal(draftInputs.memo_blocks[0].text, savedInputs.memo_blocks[0].text);
    }
    assert.equal((await request(`/api/meetings/session?id=${sid}`)).session.title,
      kind === "accept" ? "Retained example closed-page title" : initial.title);
    console.log(JSON.stringify({ revision, mode, kind }));
  } else {
    assert.equal(flowStore.get().preparedSid, sid);
    assert.equal(revision, initial.note_revision);
    const joined = await relay("old", kind === "room" && mode === "device");
    if (kind === "room" && mode === "device") await relay();
    await settle();
    if (mode === "device") {
      assert.ok(revision, "fresh reattachment captures the restored revision");
      notes.setNoteInfo({ title: "Editable example prepared title", agenda: "Editable example prepared agenda", meetingPurpose: "progress", participantsText: "Editable example guest" });
      notes.noteMemo.updateText("b1", "Editable example prepared memo");
      if (kind === "room") await relay();
      await flushTimers(); await settle();
      assert.equal((await request(`/api/meetings/session?id=${sid}`)).session.title, "Editable example prepared title");
      assert.equal((await request(`/api/meetings/inputs?session_id=${sid}`)).memo_blocks[0].text, "Editable example prepared memo");
      await request("/api/meetings/start", { prepared_session_id: sid, mime_type: "audio/webm" });
      flowStore.set({ isRecording: true, recordingSid: sid }); prepared.setPrepared(null);
      notes.setNoteInfo({ title: "Editable example recording title" });
      if (kind === "room") await relay();
      await flushTimers(); await settle();
      notes.noteMemo.updateText("b1", "Editable example recording first memo");
      if (kind === "room") await relay();
      await flushTimers(); await settle();
      notes.noteMemo.updateText("b1", "Editable example recording memo");
      if (kind === "room") await relay();
      await flushTimers(); await settle();
      assert.equal(notes.noteStore.get().sid, sid, "adoption keeps the same bound note");
      assert.equal(notes.noteRevisionFor(sid), revision, "adoption keeps the same opened copy");
      assert.equal((await request(`/api/meetings/session?id=${sid}`)).session.title, "Editable example recording title");
      assert.equal((await request(`/api/meetings/inputs?session_id=${sid}`)).memo_blocks[0].text, "Editable example recording memo");
    } else {
      await request("/api/meetings/start", { prepared_session_id: sid, mime_type: "audio/webm" });
      flowStore.set({ isRecording: true, recordingSid: sid }); prepared.setPrepared(null);
      notes.setNoteInfo({ title: "Retired example device title" });
      await flushTimers();
      if (kind === "room") {
        for (const frame of joined.frames) Socket.current.emit(frame);
        await relay(); await relay();
      }
      notes.noteMemo.updateText("b1", "Retired example device memo");
      if (kind === "room") await relay();
      await flushTimers(); await control("arrived");
      await trashRecording(sid);
      const restored = await request("/api/meetings/restore", { session_id: sid });
      assert.notEqual(restored.session.note_revision, revision);
      await past.openDetail(sid);
      await notes.bindNote(past.pastStore.get().selected, []);
      await control("release"); await settle();
      assert.equal(notes.retainedNote(sid)?.blocks[0].text, "Retired example device memo");
      await flushTimers(); await settle();
      assert.equal((await request(`/api/meetings/session?id=${sid}`)).session.title, initial.title);
      assert.equal((await request(`/api/meetings/inputs?session_id=${sid}`)).memo_blocks[0].text, savedInputs.memo_blocks[0].text);
    }
    const beforeRestart = (await request(`/api/meetings/session?id=${sid}`)).session.note_revision;
    await control("restart");
    assert.equal((await request(`/api/meetings/session?id=${sid}`)).session.note_revision, beforeRestart);
    console.log(JSON.stringify({ revision, mode, kind }));
  }
}
