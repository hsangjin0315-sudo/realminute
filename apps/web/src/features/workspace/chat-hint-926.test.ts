import { afterEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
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

describe("settled conversation hint names no phone-only tab", () => {
  afterEach(() => { mock.restoreAll(); wsStore().set(structuredClone(initial)); });

  it("settled meeting without minutes guides to the shared edit control", async () => {
    wsStore().set({ ...structuredClone(initial), sid: "synthetic-meeting" });
    mockSession({ review_stage: "failed", minutes_current_version: null });
    await wsOp().refreshInputMode();
    const s = wsStore().get();
    assert.equal(s.chatDisabled, true);
    assert.equal(s.chatSettled, true);
    assert.ok(s.chatHint.includes("회의록의 편집 버튼에서 수정하세요"));
    assert.match(s.chatHint, /메모만으로 작성/);
    assert.ok(!s.chatHint.includes("회의록 탭"));
  });

  it("completed meeting with minutes keeps the follow-up revise input", async () => {
    wsStore().set({ ...structuredClone(initial), sid: "synthetic-meeting" });
    mockSession({ review_stage: "idle", minutes_current_version: 2 });
    await wsOp().refreshInputMode();
    const s = wsStore().get();
    assert.equal(s.chatDisabled, false);
    assert.equal(s.chatSettled, false);
    assert.match(s.chatHint, /수정을 요청할 수 있습니다/);
  });
});
