import { afterEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { wsOp, wsStore } from "./workspace-store.ts";

const initial = structuredClone(wsStore().get());
afterEach(() => { mock.restoreAll(); wsStore().set(structuredClone(initial)); });

function mockPeerRunning() {
  mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
    const path = new URL(String(url), "http://localhost").pathname;
    if (path.endsWith("/recovery/status")) {
      return Response.json({ ok: true, reason_code: "active_job", job_id: "peer-job-1047", phase: "authoring" });
    }
    if (path.endsWith("/session")) {
      return Response.json({ session: { review_stage: "review_pending", minutes_current_version: 2 } });
    }
    if (String(init?.method ?? "GET").toUpperCase() === "POST" && path.endsWith("/revise")) {
      return Response.json(
        { ok: false, error: "진행 중인 작업이 있어 수정 요청을 접수할 수 없습니다 (현재: authoring).", job_id: "peer-job-1047" },
        { status: 409 },
      );
    }
    return Response.json({ ok: true });
  });
}

describe("peer revision lock (#1047)", () => {
  it("locks the input with the working notice while another screen's job runs", async () => {
    wsStore().set({ ...structuredClone(initial), sid: "synthetic-meeting" });
    mockPeerRunning();
    await wsOp().refreshInputMode();
    const s = wsStore().get();
    assert.equal(s.chatDisabled, true);
    assert.equal(s.sendDisabled, true);
    assert.match(s.chatHint, /작업이 진행 중입니다/);
    assert.equal(s.lastJobStage, "authoring");
  });

  it("refuses in plain words without the internal stage name and keeps the draft", async () => {
    wsStore().set({
      ...structuredClone(initial),
      sid: "synthetic-meeting",
      currentVersion: 2,
      chatDraft: "비의 추가 질문입니다.",
      chatMessages: [],
    });
    mockPeerRunning();
    await wsOp().submitRevise();
    const s = wsStore().get();
    assert.match(s.chatHint, /지금은 수정을 보낼 수 없습니다/);
    assert.doesNotMatch(s.chatHint, /현재:/);
    assert.doesNotMatch(s.chatHint, /authoring/);
    assert.match(s.chatHint, /다시/);
    assert.equal(s.chatDraft, "비의 추가 질문입니다.");
    assert.equal(s.sendDisabled, true);
  });
});
