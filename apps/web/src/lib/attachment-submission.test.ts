import assert from "node:assert/strict";
import { afterEach, it, mock } from "node:test";
import { AttachmentSubmissionCancelled, missingAttachmentChoice, postTranscribe } from "./attachment-submission.ts";
import { answerConfirms } from "./confirm-fake.ts";
import { closeUnansweredConfirm } from "./notice-fakes.ts";

const missing = (id: string) => Response.json({ ok: false, block: "missing-attachments",
  error: "Missing reference", missing_attachments: [{ id, name: id.split("/").at(-1) }] }, { status: 409 });
afterEach(() => { missingAttachmentChoice.get().pending?.choose(false); mock.restoreAll(); });
async function choice() {
  for (let i = 0; i < 30 && !missingAttachmentChoice.get().pending; i++) await new Promise(r => setImmediate(r));
  const pending = missingAttachmentChoice.get().pending;
  assert.ok(pending);
  return pending;
}
it("return preserves request and never submits an omission", async () => {
  let requests = 0;
  mock.method(globalThis, "fetch", async () => { requests++; return missing("inputs/attachments/demo.txt"); });
  const payload = { session_id: "synthetic-a", attachment_ids: ["inputs/attachments/demo.txt"] };
  const task = postTranscribe(payload);
  const rejected = assert.rejects(task, AttachmentSubmissionCancelled);
  (await choice()).choose(false);
  await rejected;
  assert.equal(requests, 1);
  assert.deepEqual(payload.attachment_ids, ["inputs/attachments/demo.txt"]);
  assert.equal("acknowledged_missing_attachment_ids" in payload, false);
});
it("force continue acknowledges exact missing IDs and asks again for a new deletion", async () => {
  const requests: Record<string, unknown>[] = [];
  mock.method(globalThis, "fetch", async (_url: string, init: RequestInit) => {
    requests.push(JSON.parse(String(init.body)));
    return requests.length === 1 ? missing("inputs/attachments/one.txt")
      : requests.length === 2 ? missing("inputs/attachments/two.txt") : Response.json({ ok: true, job_id: "synthetic-job" });
  });
  const task = postTranscribe({ session_id: "synthetic-a", attachment_ids: ["inputs/attachments/one.txt", "inputs/attachments/two.txt"] });
  (await choice()).choose(true);
  (await choice()).choose(true);
  assert.equal((await task).job_id, "synthetic-job");
  assert.deepEqual(requests[1].acknowledged_missing_attachment_ids, ["inputs/attachments/one.txt"]);
  assert.deepEqual(requests[2].acknowledged_missing_attachment_ids, ["inputs/attachments/one.txt", "inputs/attachments/two.txt"]);
});
it("changing context while the warning is open cannot authorize the old request", async () => {
  let current = true, requests = 0;
  mock.method(globalThis, "fetch", async () => { requests++; return missing("inputs/attachments/demo.txt"); });
  const task = postTranscribe({ session_id: "synthetic-a" }, () => current);
  const rejected = assert.rejects(task, AttachmentSubmissionCancelled);
  const prompt = await choice();
  current = false;
  prompt.choose(true);
  await rejected;
  assert.equal(requests, 1);
});

for (const proceed of [false, true]) {
  it(`short recording requires explicit consent (${proceed ? "continue" : "return"})`, async () => {
    const previous = Object.getOwnPropertyDescriptor(globalThis, "window");
    const requests: Record<string, unknown>[] = [];
    let prompts = 0;
    Object.defineProperty(globalThis, "window", { configurable: true, value: {} });
    const stopAnswering = answerConfirms((ask) => {
      prompts++;
      assert.match(ask.description, /내용이 부족/);
      assert.doesNotMatch(`${ask.title} ${ask.description}`, /force_short/);
      return proceed;
    });
    mock.method(globalThis, "fetch", async (_url: string, init: RequestInit) => {
      const body = JSON.parse(String(init.body)); requests.push(body);
      return body.force_short ? Response.json({ ok: true, job_id: "synthetic-short-job" })
        : Response.json({ ok: false, block: "recording-too-short", error: "Synthetic short recording" }, { status: 422 });
    });
    const payload = { session_id: "synthetic-short", attachment_ids: ["inputs/attachments/demo.txt"] };
    try {
      if (proceed) assert.equal((await postTranscribe(payload)).job_id, "synthetic-short-job");
      else await assert.rejects(postTranscribe(payload), /보관/);
      assert.equal(prompts, 1);
      assert.equal(requests.length, proceed ? 2 : 1);
      assert.deepEqual(payload, { session_id: "synthetic-short", attachment_ids: ["inputs/attachments/demo.txt"] });
      if (proceed) assert.deepEqual(requests[1], { ...requests[0], force_short: true });
    } finally {
      stopAnswering();
      closeUnansweredConfirm();
      if (previous) Object.defineProperty(globalThis, "window", previous);
      else Reflect.deleteProperty(globalThis, "window");
    }
  });
}
it("a background short rejection cannot open a prompt or start a job", async () => {
  let calls = 0;
  mock.method(globalThis, "fetch", async () => {
    calls++;
    return Response.json({ ok: false, block: "recording-too-short" }, { status: 422 });
  });
  await assert.rejects(postTranscribe({ session_id: "synthetic-background" }, () => false), /보관/);
  assert.equal(calls, 1);
});
