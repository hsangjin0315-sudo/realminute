import { afterEach, test, mock } from "node:test";
import assert from "node:assert/strict";
import { wsOp, wsStore } from "./workspace-store.ts";

const initial = structuredClone(wsStore().get());
afterEach(() => { mock.restoreAll(); wsStore().set(structuredClone(initial)); });

test("a stale input-mode read cannot restore an outdated stage over a newer one (#496)", async () => {
  wsStore().set({ ...structuredClone(initial), sid: "synthetic-meeting", currentVersion: 2 });
  let releaseOld!: (response: Response) => void;
  let sessionCalls = 0;
  mock.method(globalThis, "fetch", async (url: string) => {
    const u = new URL(String(url), "http://localhost");
    if (u.pathname.endsWith("/meetings/session")) {
      sessionCalls += 1;
      if (sessionCalls === 1) {
        return new Promise<Response>((resolve) => { releaseOld = resolve; });
      }
      return Response.json({ session: {
        review_stage: "awaiting_answer",
        minutes_current_version: 2,
        pending_questions: [{ id: "q-new", question: "Which synthetic date?" }],
      } });
    }
    if (u.pathname.endsWith("/meetings/pending")) {
      return Response.json({ job_id: null, questions: [] });
    }
    return Response.json({ ok: true });
  });
  const old = wsOp().refreshInputMode();
  // Let the first session request start before the second read begins.
  await new Promise((r) => setTimeout(r, 0));
  await wsOp().refreshInputMode();
  assert.equal(wsStore().get().lastFetchStage, "awaiting_answer");
  assert.equal(wsStore().get().confirmQuestions[0]?.id, "q-new");
  assert.equal(wsStore().get().chatSendLabel, "답변 보내기");
  releaseOld(Response.json({ session: {
    review_stage: "review_pending",
    minutes_current_version: 2,
  } }));
  await old;
  const kept = wsStore().get();
  assert.equal(kept.lastFetchStage, "awaiting_answer");
  assert.equal(kept.confirmQuestions[0]?.id, "q-new");
  assert.equal(kept.chatSendLabel, "답변 보내기");
  assert.equal(kept.chatDisabled, false);
});
