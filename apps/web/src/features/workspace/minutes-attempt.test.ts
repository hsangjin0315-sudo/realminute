import assert from "node:assert/strict";
import { afterEach, beforeEach, describe, it, mock } from "node:test";
import { badgeOf, describeSession } from "../../lib/policy.ts";
import { wsOp, wsStore } from "./workspace-store.ts";

const initial = structuredClone(wsStore().get());

describe("current minutes and the pending authoring attempt", () => {
  beforeEach(() => wsStore().set({ ...structuredClone(initial), sid: "synthetic-meeting", currentVersion: 2 }));
  afterEach(() => {
    mock.restoreAll();
    wsStore().set(structuredClone(initial));
  });

  for (const result of [
    { minutes_version: null, minutes_versions: [] },
    { minutes_version: 2, minutes_versions: [] },
    {},
  ]) {
    it(`keeps preserved minutes answerable without enabling dismissal: ${JSON.stringify(result)}`, async () => {
      mock.method(globalThis, "fetch", async (url: string) => {
        const path = new URL(String(url), "http://localhost").pathname;
        if (path.endsWith("/session")) return Response.json({ session: {
          review_stage: "awaiting_answer", minutes_current_version: 2,
        } });
        if (path.endsWith("/pending")) return Response.json({ job_id: "synthetic-job", questions: [
          { id: "q1", question: "Which synthetic date?" },
        ] });
        assert.ok(path.endsWith("/job"));
        return Response.json({ job: { session_id: "synthetic-meeting", stage: "awaiting_answer", result } });
      });
      await wsOp().refreshInputMode();
      const state = wsStore().get();
      assert.equal(state.currentVersion, 2);
      assert.equal(state.confirmVersion, null);
      assert.equal(state.lastAwaitingJobId, "synthetic-job");
      assert.equal(state.confirmQuestions[0].id, "q1");
      assert.equal(state.chatDisabled, false);
      assert.equal(state.chatSendLabel, "답변 보내기");
      assert.equal(state.cancelVisible, true);
    });
  }

  it("uses the registered attempt output for confirmation even after current has moved", async () => {
    mock.method(globalThis, "fetch", async (url: string) => {
      const path = new URL(String(url), "http://localhost").pathname;
      if (path.endsWith("/session")) return Response.json({ session: {
        review_stage: "awaiting_answer", minutes_current_version: 4,
      } });
      if (path.endsWith("/pending")) return Response.json({ job_id: "synthetic-job", questions: [
        { id: "q1", question: "Which synthetic date?" },
      ] });
      return Response.json({ job: { session_id: "synthetic-meeting", stage: "awaiting_answer",
        result: { minutes_version: 3, minutes_versions: [3] } } });
    });
    await wsOp().refreshInputMode();
    assert.equal(wsStore().get().confirmVersion, 3);
    assert.equal(wsStore().get().lastAwaitingJobId, "synthetic-job");
    assert.equal(wsStore().get().cancelVisible, true);
  });

  it("retains the answer job when output verification fails", async () => {
    wsStore().set({ confirmVersion: 2 });
    mock.method(globalThis, "fetch", async (url: string) => {
      const path = new URL(String(url), "http://localhost").pathname;
      if (path.endsWith("/session")) return Response.json({ session: {
        review_stage: "awaiting_answer", minutes_current_version: 2,
      } });
      if (path.endsWith("/pending")) return Response.json({ job_id: "synthetic-job", questions: [
        { id: "q1", question: "Which synthetic date?" },
      ] });
      return Response.json({ ok: false }, { status: 503 });
    });
    await wsOp().refreshInputMode();
    assert.equal(wsStore().get().confirmVersion, null);
    assert.equal(wsStore().get().lastAwaitingJobId, "synthetic-job");
    assert.equal(wsStore().get().chatDisabled, false);
    assert.equal(wsStore().get().cancelVisible, true);
  });

  it("does not apply a late attempt result after switching meetings", async () => {
    let release!: (response: Response) => void;
    const result = new Promise<Response>((resolve) => { release = resolve; });
    let started!: () => void;
    const lookup = new Promise<void>((resolve) => { started = resolve; });
    mock.method(globalThis, "fetch", async (url: string) => {
      const path = new URL(String(url), "http://localhost").pathname;
      if (path.endsWith("/session")) return Response.json({ session: {
        review_stage: "awaiting_answer", minutes_current_version: 2,
      } });
      if (path.endsWith("/pending")) return Response.json({ job_id: "synthetic-job", questions: [] });
      started();
      return result;
    });
    const pending = wsOp().refreshInputMode();
    await lookup;
    wsStore().set({ sid: "synthetic-other", confirmVersion: 7, lastAwaitingJobId: "other-job" });
    release(Response.json({ job: { session_id: "synthetic-meeting", stage: "awaiting_answer",
      result: { minutes_version: 3, minutes_versions: [3] } } }));
    await pending;
    assert.equal(wsStore().get().sid, "synthetic-other");
    assert.equal(wsStore().get().confirmVersion, 7);
    assert.equal(wsStore().get().lastAwaitingJobId, "other-job");
  });

  for (const stage of ["failed", "unclear_retry_needed"] as const) {
    it(`keeps the preserved document with revise input after resume recovery: ${stage}`, async () => {
      const session = { session_id: "synthetic-meeting", status: "completed",
        review_stage: stage, status_bucket: "failed", minutes_current_version: 2 } as const;
      wsStore().set({ confirmVersion: 2, lastAwaitingJobId: "synthetic-job",
        docRaw: "Synthetic preserved minutes" });
      mock.method(globalThis, "fetch", async (url: string) => {
        assert.ok(new URL(String(url), "http://localhost").pathname.endsWith("/session"));
        return Response.json({ session });
      });
      await wsOp().refreshInputMode();
      const state = wsStore().get();
      assert.equal(state.lastFetchStage, stage);
      assert.equal(state.currentVersion, 2);
      assert.equal(state.docRaw, "Synthetic preserved minutes");
      assert.equal(state.confirmVersion, null);
      assert.equal(state.lastAwaitingJobId, null);
      assert.equal(state.chatDisabled, false);
      assert.equal(state.chatSettled, false);
      assert.equal(state.sendDisabled, false);
      assert.match(state.chatHint, /수정을 요청할 수 있습니다/);
      assert.equal(state.cancelVisible, false);
      assert.equal(describeSession(session),
        `${stage === "failed" ? "문제 발생" : "확인 필요"} (기존 판본 v2 보존)`);
      assert.deepEqual(badgeOf(session), { text: "문제 발생", tone: "danger" });
    });
  }
});

it("list wording separates failed or awaiting attempts from preserved completed minutes", () => {
  const session = { session_id: "synthetic-meeting", status: "completed", minutes_current_version: 2 };
  assert.equal(describeSession({ ...session, review_stage: "failed" }), "문제 발생 (기존 판본 v2 보존)");
  assert.equal(describeSession({ ...session, review_stage: "unclear_retry_needed" }), "확인 필요 (기존 판본 v2 보존)");
  assert.equal(describeSession({ ...session, review_stage: "awaiting_answer" }), "답변 필요 (기존 판본 v2 보존)");
  assert.deepEqual(badgeOf({ ...session, review_stage: "failed", status_bucket: "failed" }),
    { text: "문제 발생", tone: "danger" });
  assert.equal(describeSession({ ...session, review_stage: "review_pending" }), "작성 완료 (판본 v2)");
  assert.equal(describeSession({ ...session, review_stage: "cancelled" }), "작성 완료 (판본 v2)");
});

for (const [stage, version, bucket, description, badge] of [
  ["author_skipped", 2, "failed", "작성 대기 (기존 판본 v2 보존)", "문제 발생"],
  ["author_skipped", null, "failed", "작성 대기", "문제 발생"],
  ["awaiting_answer", 2, "awaiting", "답변 필요 (기존 판본 v2 보존)", "답변 필요"],
  ["failed", 2, "failed", "문제 발생 (기존 판본 v2 보존)", "문제 발생"],
  ["unclear_retry_needed", 2, "failed", "확인 필요 (기존 판본 v2 보존)", "문제 발생"],
  ["transcript_low", 2, "awaiting", "전사 분량 확인 필요 (기존 판본 v2 보존)", "전사 확인 필요"],
  ["review_pending", 3, "done", "작성 완료 (판본 v3)", "작성 완료"],
  ["validation_failed", 3, "done", "작성 완료 (판본 v3)", "작성 완료"],
  ["cancelled", 2, "done", "작성 완료 (판본 v2)", "작성 완료"],
  ["cancelled", null, "failed", "취소됨", "회의록 작성 취소"],
  ["idle", 2, "done", "작성 완료 (판본 v2)", "작성 완료"],
  ["idle", null, "active", "녹음 완료", "녹음만"],
  ["review_pending", null, "active", "작성 완료", "진행 중"],
  ["validation_failed", null, "active", "작성됐으나 양식 확인 필요", "진행 중"],
] as const) {
  it(`keeps the session classification contract for ${stage} with current ${version}`, () => {
    const session = { session_id: "synthetic-meeting", status: "completed" as const,
      review_stage: stage, minutes_current_version: version, status_bucket: bucket,
      duration_seconds: 120 };
    assert.equal(describeSession(session), description);
    assert.equal(badgeOf(session).text, badge);
  });
}
