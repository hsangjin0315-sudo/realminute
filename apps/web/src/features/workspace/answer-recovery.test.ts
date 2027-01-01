import assert from "node:assert/strict";
import { afterEach, beforeEach, it, mock } from "node:test";
import { wsOp, wsStore } from "./workspace-store.ts";
const initial = structuredClone(wsStore().get());
beforeEach(() => wsStore().set({ ...structuredClone(initial), sid: "synthetic-answer-session",
  chatDraft: "Synthetic extra answer", answerDrafts: { q1: "Synthetic answer" }, lastFetchStage: "awaiting_answer" }));
afterEach(() => { mock.restoreAll(); wsStore().set(structuredClone(initial)); });
it("a conflicting second answer preserves drafts and removes only the optimistic echo", async () => {
  mock.method(globalThis, "fetch", async () => Response.json({ ok: false, block: "answer-already-submitted",
    error: "A different answer is already being written" }, { status: 409 }));
  await wsOp().submitAnswer("synthetic-job", [{ id: "q1", answer: "Synthetic answer" }]);
  const state = wsStore().get();
  assert.equal(state.chatDraft, "Synthetic extra answer");
  assert.equal(state.answerDrafts.q1, "Synthetic answer");
  assert.equal(state.lastFetchStage, "awaiting_answer");
  assert.equal(state.echo, null);
  assert.equal(state.sending, null);
  assert.match(state.chatHint, /입력은 그대로/);
});
it("an ambiguous response cannot use another screen's authoring stage as receipt for our answer", async () => {
  mock.method(globalThis, "fetch", async (url: string) => {
    if (String(url).includes('/answer')) return Response.json({ error: "gateway" }, { status: 502 });
    return Response.json({ job: { stage: "authoring", accepted_answers: [{ id: "q1", answer: "Other screen's answer" }] } });
  });
  await wsOp().submitAnswer("synthetic-job", [{ id: "q1", answer: "Synthetic answer" }]);
  assert.equal(wsStore().get().chatDraft, "Synthetic extra answer");
  assert.equal(wsStore().get().answerDrafts.q1, "Synthetic answer");
  assert.equal(wsStore().get().sending, null);
});
