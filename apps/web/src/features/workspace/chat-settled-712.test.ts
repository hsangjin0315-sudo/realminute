import { afterEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { wsOp, wsStore } from "./workspace-store.ts";

const initial = structuredClone(wsStore().get());

function mockSession(session: Record<string, unknown>) {
  mock.method(globalThis, "fetch", async (url: string) => {
    const path = new URL(String(url), "http://localhost").pathname;
    if (path.endsWith("/session")) return Response.json({ session });
    if (path.endsWith("/pending")) return Response.json({ job_id: null, questions: [] });
    return Response.json({ ok: true });
  });
}

describe("settled conversation input (#712)", () => {
  afterEach(() => { mock.restoreAll(); wsStore().set(structuredClone(initial)); });

  it("completed meeting keeps the input for follow-up revise requests", async () => {
    wsStore().set({ ...structuredClone(initial), sid: "synthetic-meeting" });
    mockSession({ review_stage: "idle", minutes_current_version: 2 });
    await wsOp().refreshInputMode();
    const s = wsStore().get();
    assert.equal(s.chatDisabled, false);
    assert.equal(s.chatSettled, false);
    assert.match(s.chatHint, /수정을 요청할 수 있습니다/);
  });

  for (const stage of ["idle", "review_pending", "validation_failed", "cancelled", "awaiting_answer"]) {
    it(`transcribing locks the input with preserved version and prior ${stage}`, async () => {
      wsStore().set({ ...structuredClone(initial), sid: "synthetic-meeting" });
      mockSession({ review_stage: stage, minutes_current_version: 2, transcribe_status: "transcribing" });
      await wsOp().refreshInputMode();
      const s = wsStore().get();
      assert.equal(s.chatDisabled, true);
      assert.equal(s.sendDisabled, true);
    });
  }

  it("onChatSend does not revise while transcribing", async () => {
    const requested: string[] = [];
    mock.method(globalThis, "fetch", async (url: string) => {
      requested.push(new URL(String(url), "http://localhost").pathname);
      return Response.json({ ok: true });
    });
    wsStore().set({ ...structuredClone(initial), sid: "synthetic-meeting",
      lastFetchStage: "review_pending", currentVersion: 2, chatDisabled: true, sendDisabled: true, chatDraft: "Synthetic edit" });
    wsOp().onChatSend();
    await new Promise((resolve) => setTimeout(resolve, 10));
    assert.deepEqual(requested, []);
  });

  it("failed meeting without minutes points at memo-only authoring", async () => {
    wsStore().set({ ...structuredClone(initial), sid: "synthetic-meeting" });
    mockSession({ review_stage: "failed", minutes_current_version: null });
    await wsOp().refreshInputMode();
    const s = wsStore().get();
    assert.equal(s.chatDisabled, true);
    assert.equal(s.chatSettled, true);
    assert.match(s.chatHint, /메모만으로 작성/);
  });

  it("failed meeting with a preserved version keeps the input for follow-up revise requests", async () => {
    wsStore().set({ ...structuredClone(initial), sid: "synthetic-meeting" });
    mockSession({ review_stage: "failed", minutes_current_version: 2 });
    await wsOp().refreshInputMode();
    const s = wsStore().get();
    assert.equal(s.chatDisabled, false);
    assert.equal(s.chatSettled, false);
    assert.match(s.chatHint, /수정을 요청할 수 있습니다/);
  });

  it("active and working meetings keep the input", async () => {
    wsStore().set({ ...structuredClone(initial), sid: "synthetic-meeting" });
    mockSession({ review_stage: "review_pending", minutes_current_version: 2 });
    await wsOp().refreshInputMode();
    assert.equal(wsStore().get().chatSettled, false);
    assert.equal(wsStore().get().chatDisabled, false);

    mock.restoreAll();
    wsStore().set({ ...structuredClone(initial), sid: "synthetic-meeting" });
    mockSession({ review_stage: "running", minutes_current_version: null });
    await wsOp().refreshInputMode();
    assert.equal(wsStore().get().chatSettled, false);
    assert.equal(wsStore().get().chatDisabled, true);
  });

  it("ChatPane hides the locked input and send button on settled meetings", () => {
    const src = readFileSync(new URL("./ChatPane.tsx", import.meta.url), "utf8");
    assert.ok(src.includes("chatSettled"), "settled branch exists");
    assert.ok(src.indexOf("chatSettled") < src.indexOf("ws-chat-input-past"),
      "locked input is rendered only when not settled");
  });
});
