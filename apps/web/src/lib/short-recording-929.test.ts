import assert from "node:assert/strict";
import { afterEach, beforeEach, it, mock } from "node:test";
import { postTranscribe, setShortConfirmUiAvailable, shortRecordingChoice } from "./attachment-submission.ts";
import { confirmShortRecording } from "./attachment-submission.ts";

async function waitPending() {
  for (let i = 0; i < 50 && !shortRecordingChoice.get().pending; i++) await new Promise((r) => setImmediate(r));
  const pending = shortRecordingChoice.get().pending;
  assert.ok(pending);
  return pending;
}

beforeEach(() => {
  setShortConfirmUiAvailable(true);
});

afterEach(() => {
  shortRecordingChoice.get().pending?.choose(false);
  setShortConfirmUiAvailable(false);
  mock.restoreAll();
});

it("short recording uses the in-app choice and never touches the native confirm", async () => {
  let confirms = 0;
  const previous = Object.getOwnPropertyDescriptor(globalThis, "window");
  Object.defineProperty(globalThis, "window", { configurable: true, value: { confirm() { confirms++; return false; } } });
  const requests: Record<string, unknown>[] = [];
  mock.method(globalThis, "fetch", async (_url: string, init: RequestInit) => {
    const body = JSON.parse(String(init.body));
    requests.push(body);
    return body.force_short ? Response.json({ ok: true, job_id: "synthetic-short-929" })
      : Response.json({ ok: false, block: "recording-too-short", error: "Synthetic short recording" }, { status: 422 });
  });
  try {
    const payload = { session_id: "synthetic-929", attachment_ids: ["inputs/attachments/demo.txt"] };
    const task = postTranscribe(payload);
    (await waitPending()).choose(true);
    assert.equal((await task).job_id, "synthetic-short-929");
    assert.equal(confirms, 0);
    assert.equal(requests.length, 2);
    assert.deepEqual(requests[1], { ...requests[0], force_short: true });
    assert.deepEqual(payload, { session_id: "synthetic-929", attachment_ids: ["inputs/attachments/demo.txt"] });
  } finally {
    if (previous) Object.defineProperty(globalThis, "window", previous);
    else Reflect.deleteProperty(globalThis, "window");
  }
});

it("returning from the in-app short choice keeps the recording without a second request", async () => {
  let confirms = 0;
  const previous = Object.getOwnPropertyDescriptor(globalThis, "window");
  Object.defineProperty(globalThis, "window", { configurable: true, value: { confirm() { confirms++; return true; } } });
  let calls = 0;
  mock.method(globalThis, "fetch", async () => {
    calls++;
    return Response.json({ ok: false, block: "recording-too-short", error: "Synthetic short recording" }, { status: 422 });
  });
  try {
    const task = postTranscribe({ session_id: "synthetic-929-return" });
    const rejected = assert.rejects(task, /보관/);
    (await waitPending()).choose(false);
    await rejected;
    assert.equal(calls, 1);
    assert.equal(confirms, 0);
    assert.equal(shortRecordingChoice.get().pending, null);
  } finally {
    if (previous) Object.defineProperty(globalThis, "window", previous);
    else Reflect.deleteProperty(globalThis, "window");
  }
});

it("a background short rejection never opens the in-app choice", async () => {
  let calls = 0;
  mock.method(globalThis, "fetch", async () => {
    calls++;
    return Response.json({ ok: false, block: "recording-too-short" }, { status: 422 });
  });
  await assert.rejects(postTranscribe({ session_id: "synthetic-929-background" }, () => false), /보관/);
  assert.equal(calls, 1);
  assert.equal(shortRecordingChoice.get().pending, null);
});

it("a stale caller cannot replace the current recording confirmation", async () => {
  const task = confirmShortRecording(() => true, "synthetic-current");
  const pending = await waitPending();
  assert.equal(await confirmShortRecording(() => false, "synthetic-stale"), false);
  assert.equal(shortRecordingChoice.get().pending, pending);
  assert.equal(pending.sessionId, "synthetic-current");
  pending.choose(false);
  assert.equal(await task, false);
  assert.equal(shortRecordingChoice.get().pending, null);
});
