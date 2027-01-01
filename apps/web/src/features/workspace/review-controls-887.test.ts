import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { answerEntryOf, wsOp, wsStore } from "./workspace-store.ts";
import { missingContextSources } from "./context-label.ts";
import { focusFirstIn } from "../../lib/focus.ts";

const initial = structuredClone(wsStore().get());

function answerCalls(fetchMock: { calls: unknown[][] }): string[] {
  return fetchMock.calls
    .map((args) => String(args[0]))
    .filter((url) => url.includes("/answer"));
}

describe("review and export controls", () => {
  beforeEach(() => {
    wsStore().set({
      ...structuredClone(initial),
      sid: "synthetic-review-887",
      lastFetchStage: "awaiting_answer",
      lastAwaitingJobId: "synthetic-job-887",
      confirmVersion: null,
      answerDrafts: { q1: "" },
      chatDraft: "",
      chatMessages: [
        { id: "m1", kind: "question", role: "agent", text: "", ts: 1, job_id: "synthetic-job-887", questions: [{ id: "q1", question: "Which synthetic date?" }] },
      ] as never,
    });
  });
  afterEach(() => {
    mock.restoreAll();
    wsStore().set(structuredClone(initial));
  });

  it("an empty inline answer asks once before going out as unconfirmed", async () => {
    const calls: unknown[][] = [];
    mock.method(globalThis, "fetch", async (url: string) => {
      calls.push([url]);
      return Response.json({ ok: true, job_id: "synthetic-job-887" });
    });
    await wsOp().submitAnswer("synthetic-job-887", [{ id: "q1", answer: "" }]);
    assert.equal(answerCalls({ calls }).length, 0);
    assert.equal(wsStore().get().emptyAnswerArmed, true);
    assert.match(wsStore().get().chatHint, /미확인/);
    await wsOp().submitAnswer("synthetic-job-887", [{ id: "q1", answer: "" }]);
    assert.equal(answerCalls({ calls }).length, 1);
    assert.equal(wsStore().get().emptyAnswerArmed, false);
  });

  it("a non-empty inline answer goes out without an extra round trip", async () => {
    const calls: unknown[][] = [];
    mock.method(globalThis, "fetch", async (url: string) => {
      calls.push([url]);
      return Response.json({ ok: true, job_id: "synthetic-job-887" });
    });
    await wsOp().submitAnswer("synthetic-job-887", [{ id: "q1", answer: "Synthetic answer" }]);
    assert.equal(answerCalls({ calls }).length, 1);
    assert.equal(wsStore().get().emptyAnswerArmed, false);
  });

  it("editing a draft after arming asks again", async () => {
    mock.method(globalThis, "fetch", async () => Response.json({ ok: true }));
    await wsOp().submitAnswer("synthetic-job-887", [{ id: "q1", answer: "" }]);
    assert.equal(wsStore().get().emptyAnswerArmed, true);
    wsOp().setAnswerDraft("q1", "x");
    assert.equal(wsStore().get().emptyAnswerArmed, false);
    wsOp().setAnswerDraft("q1", "");
    await wsOp().submitAnswer("synthetic-job-887", [{ id: "q1", answer: "" }]);
    assert.equal(wsStore().get().emptyAnswerArmed, true);
  });

  it("a versioned confirm panel without any answer still needs one line", async () => {
    wsStore().set({
      confirmVersion: 3,
      confirmQuestions: [{ id: "q1", question: "Which synthetic date?" }] as never,
      chatDraft: "",
      answerDrafts: { q1: "" },
    });
    const calls: unknown[][] = [];
    mock.method(globalThis, "fetch", async (url: string) => {
      calls.push([url]);
      return Response.json({ ok: true });
    });
    await wsOp().submitAnswer("synthetic-job-887", [{ id: "q1", answer: "" }].filter((a) => a.answer).map(({ id, answer }) => ({ id, answer })));
    assert.equal(answerCalls({ calls }).length, 0);
    assert.equal(wsStore().get().emptyAnswerArmed, false);
    assert.match(wsStore().get().chatHint, /한 건 이상/);
  });

  it("exactly one answer entry is open at a time", () => {
    const inline = [
      { id: "m1", kind: "question", role: "agent", text: "", ts: 1 },
    ] as never;
    assert.equal(answerEntryOf(inline, "awaiting_answer", null, []), "inline");
    assert.equal(
      answerEntryOf([], "awaiting_answer", 3, [{ id: "q1", question: "Which synthetic date?" }] as never),
      "confirm",
    );
    assert.equal(answerEntryOf([], "awaiting_answer", 3, [{ id: "q1", question: "  " }] as never), null);
    assert.equal(answerEntryOf(inline, "review_pending", null, []), null);
    assert.equal(answerEntryOf([], "awaiting_answer", null, []), null);
  });

  it("only failing context sources are reported", () => {
    assert.deepEqual(missingContextSources(null), []);
    assert.deepEqual(
      missingContextSources({ at: "t", sources: {
        search: { status: "ok" },
        vocabulary: { status: "disabled" },
      } }),
      [],
    );
    const missing = missingContextSources({ at: "t", sources: {
      search: { status: "ok" },
      projects: { status: "error", error_code: "project_missing" },
    } });
    assert.equal(missing.length, 1);
    assert.equal(missing[0].key, "projects");
  });

  it("opening the export popover moves to its first item", () => {
    let focused = 0;
    const root = {
      querySelector: (selectors: string) => {
        assert.match(selectors, /a\[href\]/);
        return { focus() { focused += 1; } };
      },
    };
    focusFirstIn(() => root);
    assert.equal(focused, 1);
    focusFirstIn(() => null);
  });
});
