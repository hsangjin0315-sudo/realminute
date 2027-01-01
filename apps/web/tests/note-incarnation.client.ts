// Invoked by note_incarnation_receiver.py from the mandatory web test phase.
// Timers/socket delivery are controlled; production stores generate every memo request.
import assert from "node:assert/strict";
import { noteHttp } from "./note-http.ts";

const [origin, sid, how, kind] = process.argv.slice(2);
const nativeFetch = globalThis.fetch;
const tick = () => new Promise<void>((done) => setImmediate(done));
const timers = new Map<number, () => void>();
let timer = 0;
const storage = new Map<string, string>();
class Socket {
  static OPEN = 1;
  static CONNECTING = 0;
  static current: Socket;
  readyState = 1;
  onopen: (() => void) | null = null;
  onmessage: ((event: { data: string }) => void) | null = null;
  sent: Record<string, unknown>[] = [];
  constructor() { Socket.current = this; }
  send(data: string) { this.sent.push(JSON.parse(data)); }
  emit(message: Record<string, unknown>) { this.onmessage?.({ data: JSON.stringify(message) }); }
}
for (const [key, value] of Object.entries({
  window: { setTimeout: (fn: () => void) => { timers.set(++timer, fn); return timer; }, clearTimeout: (id: number) => timers.delete(id), setInterval: () => 0, clearInterval() {}, addEventListener() {} },
  document: { activeElement: null, getElementById: () => null, addEventListener() {} },
  location: { protocol: "http:", host: new URL(origin).host, hash: "" },
  history: { replaceState() {} },
  sessionStorage: { getItem: (k: string) => storage.get(k) ?? null, setItem: (k: string, v: string) => storage.set(k, v) },
  localStorage: { getItem: (k: string) => storage.get(k) ?? null, setItem: (k: string, v: string) => storage.set(k, v) },
  WebSocket: Socket, HTMLTextAreaElement: class {},
})) Object.defineProperty(globalThis, key, { configurable: true, value });

const http = noteHttp(nativeFetch, origin);
globalThis.fetch = http.fetch;
async function request(path: string, body?: unknown) {
  const r = await nativeFetch(new URL(path, origin), body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json", "X-Requested-With": "XMLHttpRequest" }, body: JSON.stringify(body),
  });
  const data = await r.json();
  assert.equal(r.status, 200, JSON.stringify(data));
  return data;
}
const control = (action: string, body = {}) => request(`/__test__/${action}`, body);
async function flushTimers() {
  const pending = [...timers.values()];
  timers.clear();
  for (const fn of pending) fn();
  await tick();
}
async function settle() {
  await http.settle();
}
const notes = await import("../src/features/note/note-store.ts");
const past = await import("../src/features/past/past-store.ts");
const { reg } = await import("../src/registry.ts");
const live = await import("../src/lib/live.ts");
reg.flow = {} as typeof reg.flow;
reg.wsPast = { sid: () => sid, bind() {}, reveal() {}, hide() {}, onStageChange() {}, refreshChat: async () => {}, refreshDoc: async () => {}, refreshWikiStatus: async () => {} };
notes.onNoteSaved((s) => { if (s) past.patchSession(s); });
live.startLive();
Socket.current.onopen?.();
await past.openDetail(sid);
await notes.bindNote(past.pastStore.get().selected, []);
const saved = notes.noteStore.get();
const fields = (label: string) => ({ title: `${label} example title`, participantsText: `${label} example guest`, agenda: `${label} example agenda\nExample next steps`, meetingPurpose: "progress" });
if (kind === "room") {
  const joined = await control("frames", { frames: Socket.current.sent.splice(0) });
  for (const frame of joined.frames) Socket.current.emit(frame);
  await settle();
}
notes.setNoteInfo(fields("Discarded"));
notes.noteMemo.updateText(notes.noteStore.get().blocks[0]?.id ?? "b1", "Discarded example memo");
const discarded = notes.noteStore.get();
if (kind === "room") {
  await control("frames", { frames: Socket.current.sent.splice(0) });
}
await flushTimers();
await control("arrived"); // The real receiver has not looked up A yet.
await request("/api/meetings/delete", { session_id: sid, confirm_title: saved.info.title });
Socket.current.emit((await control("notices")).notices.at(-1));
async function restore() {
  if (how === "local") await past.restoreSession(sid);
  else {
    await request("/api/meetings/restore", { session_id: sid }); // Another viewer's operation.
    await past.openDetail(sid);
  }
}
await restore();
assert.deepEqual(notes.retainedNote(sid)?.info, discarded.info);
assert.deepEqual(notes.retainedNote(sid)?.blocks, discarded.blocks);
assert.deepEqual(past.pastStore.get().restoreOffer?.info, fields("Discarded"));
assert.deepEqual(notes.noteStore.get().info, saved.info);
assert.deepEqual(notes.noteStore.get().blocks, saved.blocks);
past.dismissRestoreOffer();
const restored = notes.noteStore.get();
const leaves = Socket.current.sent.filter((frame) => frame.t === "edit.leave").length;
await control("release");
await settle();
assert.equal(Socket.current.sent.filter((frame) => frame.t === "edit.leave").length, leaves, "a retired response cannot leave the restored room");
assert.deepEqual(notes.noteStore.get(), restored, "old requests cannot revive discarded content");
assert.equal(past.pastStore.get().restoreOffer, null);
assert.equal(past.pastStore.get().trashedSid, null);
assert.equal(notes.isNoteFrozen(sid), false);
assert.equal(notes.retainedNoteCount(sid), 0);
const first = await request(`/api/meetings/session?id=${sid}`);
assert.ok(first.session.note_revision);
const inputs = await request(`/api/meetings/inputs?session_id=${sid}`);
assert.equal(first.session.title, saved.info.title);
assert.equal(first.session.agenda, saved.info.agenda);
assert.equal(first.session.meeting_purpose, saved.info.meetingPurpose);
assert.equal(inputs.participants_text, saved.info.participantsText);
assert.equal(inputs.memo_blocks[0].text, saved.blocks[0].text);
assert.equal(inputs.memo_lines[0].value.text, saved.blocks[0].text);
assert.equal(inputs.memo_lines[0].id, saved.blocks[0].id);
await control("restart");
assert.equal((await request(`/api/meetings/session?id=${sid}`)).session.note_revision, first.session.note_revision);

// A second trash cycle must still offer and save exactly the chosen text.
notes.setNoteInfo(fields("Accepted"));
notes.noteMemo.updateText(notes.noteStore.get().blocks[0]?.id ?? "b1", "Accepted example memo");
await request("/api/meetings/delete", { session_id: sid, confirm_title: saved.info.title });
Socket.current.emit((await control("notices")).notices.at(-1));
await restore();
assert.deepEqual(notes.noteStore.get().info, saved.info);
assert.deepEqual(notes.noteStore.get().blocks, saved.blocks);
past.acceptRestoreOffer();
await flushTimers();
await settle();
const accepted = await request(`/api/meetings/session?id=${sid}`);
const acceptedInputs = await request(`/api/meetings/inputs?session_id=${sid}`);
assert.notEqual(accepted.session.note_revision, first.session.note_revision);
assert.equal(accepted.session.title, fields("Accepted").title);
assert.equal(accepted.session.agenda, fields("Accepted").agenda);
assert.equal(accepted.session.meeting_purpose, "progress");
assert.equal(acceptedInputs.participants_text, fields("Accepted").participantsText);
assert.ok(acceptedInputs.memo_blocks.some((b) => b.text === "Accepted example memo"), "the accepted memo reaches the server blocks");
assert.ok(acceptedInputs.memo_lines.some((l) => l.value.text === "Accepted example memo"), "the accepted memo reaches the server lines");
assert.equal(past.pastStore.get().restoreOffer, null);
await notes.bindNote(null, []);
await past.openDetail(sid);
await notes.bindNote(past.pastStore.get().selected, []);
assert.equal(notes.noteStore.get().info.title, fields("Accepted").title);
assert.ok(notes.noteStore.get().blocks.some((b) => b.text === "Accepted example memo"), "the reopened note shows the accepted memo");
console.log(JSON.stringify({ revision: accepted.session.note_revision, how, kind }));
