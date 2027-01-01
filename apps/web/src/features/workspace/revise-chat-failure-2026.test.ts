import { afterEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { reg } from "../../registry.ts";
import { config, offerFeature } from "../../lib/config.ts";
import { pastStore } from "../past/past-store.ts";
import { recoveryNotice, REVISION_INPUT_HINT, wsOp, wsStore } from "./workspace-store.ts";

const initial = structuredClone(wsStore().get());
const originalPast = reg.past;
const features = config.features;
const selected = pastStore.get().selected;

afterEach(() => {
  mock.restoreAll();
  wsStore().set(structuredClone(initial));
  reg.past = originalPast;
  config.features = features;
  pastStore.set({ selected });
});

const sid = "synthetic-recovery";
const cause = "작업이 끝나지 못했습니다.";
const resend = "기존 회의록 v1은 보존돼 있습니다. 수정 대화에서 같은 요청을 다시 보내 주세요.";

function respond(action: string, target: number | null, detail: string, version: number | null, stage = "failed") {
  reg.past = { ...reg.past, refreshSessions: async () => {} };
  mock.method(globalThis, "fetch", async (url: string) => {
    const path = new URL(String(url), "http://localhost").pathname;
    if (path.endsWith("/recovery/status")) return Response.json({
      ok: true, session_id: sid, phase: "minutes_failed", action, target_version: target,
      fail_code: "unknown", fail_cause: cause, action_detail: detail,
    });
    if (path.endsWith("/session")) return Response.json({
      ok: true, session: { session_id: sid, review_stage: stage, minutes_current_version: version },
    });
    return Response.json({ ok: true, messages: [] });
  });
}

describe("revision failure in chat", () => {
  for (const order of ["chat first", "recovery first"]) {
    for (const word of ["저장", "보존"]) {
      it(`reuses the transcript after first authoring fails (${order}, ${word})`, async () => {
        const detail = `${cause} 전사는 ${word}돼 있습니다. 「다시 작성」을 누르면 전사를 그대로 씁니다.`;
        respond("retry_rewrite", null, detail, null);
        wsStore().set({ sid, currentVersion: null });
        const op = wsOp();
        if (order === "chat first") await op.refreshChat();
        await op.refreshRecoveryStatus();
        if (order === "recovery first") await op.refreshChat();
        assert.equal(wsStore().get().chatHint, detail);
        await op.refreshChat();
        const state = wsStore().get();
        assert.equal(state.chatHint, detail);
        assert.ok(state.chatDisabled && state.chatSettled);
      });
    }
  }

  for (const [action, expected] of [
    ["retry_rewrite", "다시 작성"], ["retranscribe", "다시 전사"], ["ops", "운영자"],
  ]) {
    it(`follows ${action} without revision instructions when detail is absent`, async () => {
      respond(action, null, "", 1);
      wsStore().set({ sid, currentVersion: 1 });
      await wsOp().refreshRecoveryStatus();
      await wsOp().refreshChat();
      const { chatHint } = wsStore().get();
      assert.ok(chatHint.includes(expected), chatHint);
      assert.doesNotMatch(chatHint, /기존 회의록|수정 대화|같은 요청/);
    });
  }

  it("rebuilds both hints for the editable version when the server omits the detail", async () => {
    respond("revise", 1, "", 1);
    wsStore().set({ sid, currentVersion: 1 });
    await wsOp().refreshRecoveryStatus();
    wsStore().set({ chatHint: "이전 안내" });
    await wsOp().refreshChat();
    const state = wsStore().get();
    assert.match(state.chatHint, /작업이 끝나지 못했습니다.*v1.*보존.*같은 요청을 다시 보내/);
    assert.equal(recoveryNotice(state.recovery)?.detail, state.chatHint);
  });

  for (const scenario of [
    "no target", "no selection", "different version", "no version", "view only", "disabled", "authoring", "awaiting_answer",
  ]) {
    it(`withholds server resend instructions for ${scenario}`, async () => {
      const stage = ["authoring", "awaiting_answer"].includes(scenario) ? scenario : "failed";
      respond("revise", scenario === "no target" ? null : 1, resend, scenario === "no version" ? null : 1, stage);
      if (scenario === "disabled") offerFeature("review", false);
      if (scenario === "view only") pastStore.set({ selected: { session_id: sid, can_edit: false } });
      wsStore().set({ sid, currentVersion: scenario === "different version" ? 2 : scenario === "no selection" ? null : 1 });
      await wsOp().refreshChat();
      await wsOp().refreshRecoveryStatus();
      const state = wsStore().get();
      assert.doesNotMatch(state.chatHint, /같은 요청/);
      assert.doesNotMatch(recoveryNotice(state.recovery)?.detail ?? "", /같은 요청/);
      if (stage === "authoring") assert.match(state.chatHint, /진행 중/);
      if (stage === "awaiting_answer") assert.match(state.chatHint, /답변 입력/);
      await wsOp().refreshChat();
      assert.doesNotMatch(wsStore().get().chatHint, /같은 요청/);
    });
  }

  it("keeps cause, preserved version and resend guidance after input refresh", async () => {
    const sid = "synthetic-chat-failure";
    wsStore().set({ ...structuredClone(initial), sid, currentVersion: 1, chatHint: REVISION_INPUT_HINT });
    reg.past = { ...reg.past, refreshSessions: async () => {} };
    const failure = {
      ok: true, session_id: sid, phase: "minutes_failed", reason_code: "author_failed",
      recoverability: "user", action: "revise", job_id: "synthetic-job", target_version: 1,
      action_detail: "기존 회의록 v1은 그대로 보존돼 있습니다. 사용 한도에 걸렸습니다. 잠시 뒤 다시 작성을 누르세요. 수정 대화에서 같은 요청을 다시 보내 주세요.",
      fail_code: "quota", fail_cause: "사용 한도에 걸렸습니다.", fail_hint: "잠시 뒤 다시 작성을 누르세요.",
      fail_detail: "사용 한도에 걸렸습니다. 잠시 뒤 다시 작성을 누르세요.",
    };
    mock.method(globalThis, "fetch", async (url: string) => {
      const path = new URL(String(url), "http://localhost").pathname;
      if (path.endsWith("/recovery/status")) return Response.json(failure);
      if (path.endsWith("/session")) {
        return Response.json({ ok: true, session: { session_id: sid, review_stage: "review_pending", minutes_current_version: 1 } });
      }
      return Response.json({ ok: true });
    });

    await wsOp().refreshRecoveryStatus();
    const hint = wsStore().get().chatHint;
    assert.match(hint, /한도/);
    assert.match(hint, /보존/);
    assert.match(hint, /다시/);
    assert.notEqual(hint, REVISION_INPUT_HINT);
    const card = recoveryNotice(wsStore().get().recovery);
    assert.ok(card);
    assert.match(card.detail, /보존/);
    assert.match(card.detail, /다시/);
    await wsOp().refreshInputMode();
    assert.equal(wsStore().get().chatHint, hint);
  });
});
