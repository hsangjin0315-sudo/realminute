import { before, describe, it } from "node:test";
import assert from "node:assert/strict";
import { fromWire, toWire } from "./memo-core.ts";
import { memoLinesOn, memoRead } from "./memo-sync-fake.ts";
import type { MemoBlock } from "../../types.ts";
import { noteInfoServers } from "./info-sync-fake.ts";

const INTAKE = "https://intake.example";
const PREPARED = "example-796-prepared";
const storage = new Map<string, string>();
storage.set("realminute-intake", JSON.stringify({ url: INTAKE, key: "k1", expiresAt: 4102444800, record: true }));

class Socket {
  static OPEN = 1;
  static CONNECTING = 0;
  static current: Socket | null = null;
  readyState = 1;
  onopen: (() => void) | null = null;
  onmessage: ((event: { data: string }) => void) | null = null;
  onclose: (() => void) | null = null;
  constructor() { Socket.current = this; queueMicrotask(() => this.onopen?.()); }
  send(data: string) { server.frame(JSON.parse(data)); }
  emit(message: Record<string, unknown>) { this.onmessage?.({ data: JSON.stringify(message) }); }
}

class FakeRecorder {
  state = "recording";
  ondataavailable: ((evt: { data: Blob }) => void) | null = null;
  onstop: (() => void) | null = null;
  onerror: (() => void) | null = null;
  start() { setTimeout(() => this.ondataavailable?.({ data: new Blob(["synthetic chunk"]) }), 0); }
  stop() { this.state = "inactive"; this.onstop?.(); }
}

const server = {
  memo: [] as MemoBlock[],
  rev: 0,
  status: "preparing",
  frame(_msg: Record<string, any>) {},
  peerTypes(lines: string[]) {
    for (const [i, text] of lines.entries()) {
      const id = `peer-${i}`;
      const after = server.memo.at(-1)?.id ?? null;
      server.memo.push({ id, text, clockTs: null, audioSec: null, source: "pre", updatedTs: null });
      const line = memoRead(toWire([server.memo.at(-1)!])).memo_lines[0];
      Socket.current?.emit({ t: "memo.line", sid: PREPARED, id, line: line.value, token: line.token, after, rev: ++server.rev });
    }
  },
  applyStop(stop: Record<string, any> | undefined) {
    if (!stop || !Array.isArray(stop.memo_blocks)) return;
    const known = new Set(server.memo.map((b) => b.id));
    server.memo.push(...fromWire(stop.memo_blocks).filter((b) => !known.has(b.id)));
  },
};

const infos = noteInfoServers();

async function fetchStub(url: string, init?: RequestInit): Promise<Response> {
  const body = typeof init?.body === "string" ? JSON.parse(init.body) : null;
  if (url.startsWith(INTAKE)) {
    const u = new URL(url);
    if (u.pathname.endsWith("/seal") && init?.method === "POST") server.applyStop(body?.meta?.stop ?? body?.stop);
    if (!init?.method || init.method === "GET") return Response.json({ ok: true, parts: [], session_id: PREPARED, done: true });
    return Response.json({ ok: true });
  }
  const u = new URL(url, "http://localhost");
  const session = { session_id: PREPARED, status: server.status, title: "", note_revision: "" };
  if (u.pathname.endsWith("/start") && body?.prepare) return Response.json({ ok: true, session_id: PREPARED, session });
  if (u.pathname.endsWith("/session")) return Response.json({ ok: true, session });
  if (u.pathname.endsWith("/sessions")) return Response.json({ ok: true, sessions: [session], total: 1 });
  if (u.pathname.endsWith("/inputs")) return Response.json({ ok: true, memo_blocks: toWire(server.memo), ...memoRead(toWire(server.memo), server.rev), participants_text: "", ...infos.inputs(PREPARED) });
  if (u.pathname.endsWith("/memo")) {
    const info = infos.memo(body);
    if (info) return Response.json(info);
  }
  if (u.pathname.endsWith("/memo") && body?.memo_lines) {
    const out = memoLinesOn(toWire(server.memo), body);
    server.memo = fromWire(out.blocks);
    return Response.json(out.data, { status: out.status });
  }
  if (u.pathname.endsWith("/profile-options")) return Response.json({ ok: true, audiences: [], short_confirm_sec: 1 });
  if (u.pathname.endsWith("/projects")) return Response.json({ ok: true, projects: [] });
  if (u.pathname.endsWith("/transcribe")) return Response.json({ ok: true, job_id: "job-796" });
  if (u.pathname.endsWith("/job")) return Response.json({ ok: true, job: { session_id: PREPARED, stage: "awaiting_answer", result: {} } });
  return Response.json({ ok: true });
}

for (const [key, value] of Object.entries({
  window: {
    setTimeout: (fn: () => void, ms = 0) => (ms >= 5000 ? 0 : setTimeout(fn, 0)),
    clearTimeout: (id: unknown) => clearTimeout(id as never), setInterval: () => 0, clearInterval() {},
    addEventListener() {}, removeEventListener() {}, confirm: () => false,
  },
  navigator: { onLine: true, mediaDevices: { getUserMedia: async () => ({ getTracks: () => [], getAudioTracks: () => [] }) } },
  document: { activeElement: null, visibilityState: "visible", getElementById: () => null, addEventListener() {}, removeEventListener() {} },
  location: { protocol: "http:", host: "realminute.example", hash: "", pathname: "/", search: "" },
  history: { replaceState() {} },
  sessionStorage: { getItem: (k: string) => storage.get(`s:${k}`) ?? null, setItem: (k: string, v: string) => storage.set(`s:${k}`, v), removeItem: (k: string) => storage.delete(`s:${k}`) },
  localStorage: { getItem: (k: string) => storage.get(k) ?? null, setItem: (k: string, v: string) => storage.set(k, v), removeItem: (k: string) => storage.delete(k), length: 0, key: () => null },
  WebSocket: Socket, MediaRecorder: FakeRecorder,
  HTMLTextAreaElement: class {}, HTMLInputElement: class {},
  requestAnimationFrame: (fn: () => void) => setTimeout(fn, 0),
})) Object.defineProperty(globalThis, key, { configurable: true, value });
globalThis.fetch = fetchStub as typeof fetch;

async function settle(rounds = 30): Promise<void> {
  for (let i = 0; i < rounds; i++) await new Promise((r) => setTimeout(r, 1));
}

async function screen() {
  const { startLive } = await import("../../lib/live.ts");
  const flow = await import("../new/flow.ts");
  const { pastStore } = await import("../past/past-store.ts");
  const { bindNote } = await import("./note-store.ts");
  const { reg } = await import("../../registry.ts");
  reg.wsPast = { sid: () => null, bind() {}, reveal() {}, hide() {}, onStageChange() {}, async refreshChat() {}, async refreshDoc() {}, async refreshWikiStatus() {} };
  let shown: unknown = null;
  pastStore.subscribe(() => {
    const selected = pastStore.get().selected;
    if (selected === shown) return;
    shown = selected;
    void bindNote(selected, []);
  });
  startLive();
  return {
    newMeeting: () => reg.flow.newMeeting(),
    start: () => flow.startRecording(),
    stop: () => flow.stopRecording(),
  };
}

describe("a peer's memo lines survive the recorder's stop (#793, #796)", () => {
  before(async () => { await settle(); });

  it("cloud relay: three lines typed by another viewer stay in the meeting after the device stops", { timeout: 20000 }, async () => {
    const ui = await screen();
    await settle();
    ui.newMeeting();
    await settle();
    await ui.start();
    await settle();
    server.peerTypes(["Example peer line one", "Example peer line two", "Example peer line three"]);
    await settle();
    await ui.stop();
    await settle(60);
    const kept = server.memo.map((b) => b.text);
    for (const line of ["Example peer line one", "Example peer line two", "Example peer line three"]) {
      assert.ok(kept.includes(line), `the meeting keeps "${line}" (kept: ${JSON.stringify(kept)})`);
    }
  });
});
