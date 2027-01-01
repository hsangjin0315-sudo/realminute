import { afterEach, test } from "node:test";
import assert from "node:assert/strict";
import { getNativeBridge, resetNativeBridgeForTest } from "./native-bridge.ts";

const posted: Record<string, any>[] = [];
let answer: Record<string, unknown> | null = null;

function bridge() {
  const listeners = new Set<(event: Event) => void>();
  posted.length = 0;
  Object.defineProperty(globalThis, "window", { configurable: true, value: {
    addEventListener: (_: string, listener: (event: Event) => void) => listeners.add(listener),
    removeEventListener: (_: string, listener: (event: Event) => void) => listeners.delete(listener),
    webkit: { messageHandlers: { realminuteNative: { postMessage(body: Record<string, any>) {
      posted.push(body);
      const payload = answer;
      queueMicrotask(() => {
        for (const listener of listeners) listener({ detail: { id: body.id, payload } } as unknown as Event);
      });
    } } } },
  } });
  resetNativeBridgeForTest();
  return getNativeBridge()!;
}

afterEach(resetNativeBridgeForTest);
const sent = () => { const { id: _, ...rest } = posted.at(-1)!; return rest; };

test("a recording names who it is for", async () => {
  answer = { ok: true, recordingKey: "k" };
  const app = bridge();
  assert.deepEqual(await app.startRecordingAs({ principal: "p" }, { title: "t" }),
    { ok: true, backgroundSupported: undefined, recordingKey: "k", error: undefined });
  assert.deepEqual(sent(), { action: "startRecording", startFields: { title: "t" }, principal: "p" });
  await app.startRecordingAs({ temporaryId: "demo@example.com" }, {}, true);
  assert.deepEqual(sent(), { action: "startRecording", startFields: {}, temporaryId: "demo@example.com", withSystemAudio: true });
});

test("an account opened from memory says so, and only then", async () => {
  answer = { ok: true, offline: true };
  assert.equal((await bridge().syncAccount())?.offline, true);
  answer = { ok: true };
  assert.ok(!("offline" in (await bridge().syncAccount())!));
});

test("kept recordings are read field by field", async () => {
  answer = { ok: true, own: [{ recordingKey: "a", sessionId: "s" }, { recordingKey: "b" }, { sessionId: "x" }, null],
    claims: [{ recordingKey: "c", id: "demo" }, { recordingKey: "d" }], others: true };
  assert.deepEqual(await bridge().listKept(["demo"]), {
    own: [{ recordingKey: "a", sessionId: "s" }, { recordingKey: "b", sessionId: undefined }],
    claims: [{ recordingKey: "c", id: "demo" }],
    others: true,
  });
  assert.deepEqual(sent(), { action: "listKept", names: ["demo"] });
  answer = { ok: false };
  assert.equal(await bridge().listKept([]), null);
});

test("claims and intake answers", async () => {
  answer = { ok: true };
  assert.deepEqual(await bridge().answerClaim("k", false), { ok: true, error: undefined });
  assert.deepEqual(sent(), { action: "answerClaim", recordingKey: "k", mine: false });
  assert.deepEqual(await bridge().receiveTemporary("k", { memo: "m" }), { ok: true, error: undefined });
  assert.deepEqual(sent(), { action: "receiveTemporary", recordingKey: "k", inputs: { memo: "m" } });
  assert.equal(await bridge().saveOfflineShell("v", "<p>"), true);
  assert.deepEqual(sent(), { action: "saveOfflineShell", version: "v", html: "<p>" });
  answer = { ok: true, rows: [{ recordingKey: "k", recordedAt: "2026-01-01T00:00:00Z", started: false, id: "typed" }, { recordingKey: "z" }] };
  assert.deepEqual(await bridge().listIntakes(),
    { ok: true, rows: [{ recordingKey: "k", recordedAt: "2026-01-01T00:00:00Z", started: false }] });
  answer = { ok: false, error: "forbidden" };
  assert.deepEqual(await bridge().listIntakes(), { ok: false, rows: [] });
  answer = null;
  assert.deepEqual(await bridge().answerClaim("k", true), { ok: false, error: "timeout" });
});
