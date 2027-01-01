import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { wsOp, wsStore } from "./workspace-store.ts";
import { effectiveEmptyStage, emptyNote, transcriptFailureCTA } from "./review-gate.ts";

const initial = structuredClone(wsStore().get());

const FAILED_RECOVERY = {
  ok: true,
  session_id: "meeting-981",
  phase: "minutes_failed",
  reason_code: "minutes_failed",
  recoverability: "ops",
  action: "ops",
  action_detail: "자동 전사에 실패했습니다. 녹음 원본은 보존돼 있습니다. 운영자에게 작업 식별자 minutes_1를 전달하세요.",
  target_version: null,
  job_id: "minutes_1",
  request_id: null,
  fail_code: "transcribe",
  fail_cause: "음성을 글로 옮기지 못했습니다.",
  fail_hint: "다시 작성을 눌러도 같으면 운영자에게 알려 주세요.",
  fail_detail: "전사 실패 (returncode=1)",
};

function routeFetch() {
  return mock.method(globalThis, "fetch", async (url: string) => {
    const u = new URL(String(url), "http://localhost");
    const path = u.pathname;
    if (path.endsWith("/recovery/status")) return Response.json(FAILED_RECOVERY);
    if (path.endsWith("/chat")) return Response.json({ ok: true, messages: [] });
    if (path.endsWith("/session")) return Response.json({ ok: true, session: { review_stage: "idle" } });
    if (path.endsWith("/pending")) return Response.json({ ok: true, job_id: null, questions: [] });
    if (path.endsWith("/job")) return Response.json({ ok: true, job: null });
    if (path.endsWith("/transcript/segments")) return Response.json({ ok: true, segments: [], next_offset: null });
    return Response.json({ ok: true });
  });
}

async function settleFor(check: () => boolean, ms = 3000) {
  const start = Date.now();
  while (!check()) {
    if (Date.now() - start > ms) break;
    await new Promise((r) => setTimeout(r, 25));
  }
}

describe("a failed minutes build shows its cause next to the retry", () => {
  beforeEach(() => {
    wsStore().set(structuredClone(initial));
  });
  afterEach(() => {
    mock.restoreAll();
    wsStore().set(structuredClone(initial));
  });

  it("a stage change to failed rereads recovery status instead of waiting for reopen", async () => {
    wsStore().set({ sid: "meeting-981", lastJobStage: "running", lastFetchStage: "idle" });
    routeFetch();
    wsOp().onStageChange("failed");
    await settleFor(() => wsStore().get().recoveryLine.length > 0);
    const st = wsStore().get();
    assert.equal(st.lastJobStage, "failed");
    assert.match(st.recoveryLine, /음성을 글로 옮기지 못했습니다/);
    assert.match(st.recoveryLine, /다시 작성/);
    assert.ok(st.recoveryDetail.length > 0);
  });

  it("the failure line keeps the job identifier and the detail keeps the full guidance", async () => {
    wsStore().set({ sid: "meeting-981", currentVersion: null });
    routeFetch();
    await wsOp().refreshRecoveryStatus();
    const st = wsStore().get();
    assert.match(st.recoveryLine, /음성을 글로 옮기지 못했습니다/);
    assert.match(st.recoveryLine, /작업 식별자 minutes_1/);
    assert.match(st.recoveryDetail, /전사 실패/);
    assert.match(st.recoveryDetail, /작업 식별자 minutes_1/);
  });

  it("reopening keeps the failed body and button instead of switching to the idle note", () => {
    assert.equal(effectiveEmptyStage("idle", "minutes_failed"), "failed");
    assert.equal(effectiveEmptyStage("", "minutes_failed"), "failed");
    const reopened = emptyNote(effectiveEmptyStage("idle", "minutes_failed"), false, false);
    assert.deepEqual(reopened, { body: "작업이 끝나지 못했습니다.", offerMake: true, failed: true });
    assert.equal(effectiveEmptyStage("running", "minutes_failed"), "running");
    assert.equal(effectiveEmptyStage("awaiting_answer", "minutes_failed"), "awaiting_answer");
    assert.equal(effectiveEmptyStage("idle", "no_minutes"), "idle");
    assert.equal(effectiveEmptyStage("idle", undefined), "idle");
  });

  it("an empty transcript tab links the failure to the doc retry", () => {
    const cta = transcriptFailureCTA("minutes_failed", "음성을 글로 옮기지 못했습니다. 다시 작성을 눌러 주세요.");
    assert.ok(cta);
    assert.match(cta.line, /음성을 글로 옮기지 못했습니다/);
    assert.equal(cta.showDocRetry, true);
    assert.equal(transcriptFailureCTA("no_minutes", ""), null);
    assert.equal(transcriptFailureCTA(undefined, ""), null);
  });
});

describe("transcription recovery guidance", () => {
  afterEach(() => {
    mock.restoreAll();
    wsStore().set(structuredClone(initial));
  });

  async function recover(status: number, { action = "ops", code = "transcribe", detail = "", rejected = false } = {}) {
    wsStore().set({ sid: FAILED_RECOVERY.session_id, currentVersion: null });
    mock.method(globalThis, "fetch", async (url: string) => {
      if (url.includes("/transcript/segments")) return Response.json({ segments: [] }, { status });
      return Response.json({
        ...(rejected ? { fail_transcription_rejected: true } : {}),
        ...FAILED_RECOVERY, action, fail_code: code, recoverability: action === "ops" ? "ops" : "user",
        action_detail: detail || (action === "ops"
          ? "자동 전사에 실패했습니다 — 음성 인식 서비스가 요청을 거부했습니다(HTTP 400). 녹음 원본과 메모는 그대로 보존돼 있습니다. 운영자 확인이 필요합니다."
          : "잠시 뒤 다시 작성해 주세요."),
        fail_hint: code === "quota" ? "한도가 풀리면 다시 작성해 주세요." : FAILED_RECOVERY.fail_hint,
      });
    });
    await wsOp().refreshRecoveryStatus();
    await wsOp().loadTranscript();
    const state = wsStore().get();
    assert.equal(state.transcript.status, "empty");
    return state;
  }

  for (const [kind, status, cause] of [
    ["loop", 404, "녹음 8분~16분 구간에서 음성 인식이 같은 말을 되풀이하며 끝나지 않았습니다"],
    ["broken", 200, "음성 인식 응답이 중간에 끊겨 전사록으로 읽지 못했습니다"],
    ["split", 404, "녹음 파일을 전사용으로 나누지 못했습니다"],
  ] as const) {
    it(`preserves the cause, originals and document link for ${kind} (${status})`, async () => {
      const detail = `자동 전사에 실패했습니다 — ${cause}. 녹음 원본과 메모는 그대로 보존돼 있습니다. 회의 제목과 날짜를 운영자에게 알려 주세요.`;
      const st = await recover(status, { detail });
      const cta = transcriptFailureCTA(st.recovery?.phase, st.recoveryLine, st.recovery);
      assert.equal(st.chatHint, detail);
      assert.equal(cta?.showDocRetry, true);
      assert.doesNotMatch(cta!.line, /작업 식별자|minutes_1|HTTP|returncode/);
    });
  }

  for (const status of [200, 404]) {
    it(`hides the rewrite link for rejected transcription (${status})`, async () => {
      const st = await recover(status, { rejected: true });
      const cta = transcriptFailureCTA(st.recovery?.phase, st.recoveryLine, st.recovery);
      assert.equal(cta?.showDocRetry, false);
      assert.match(cta!.line, /운영자/);
      assert.doesNotMatch(cta!.line, /다시|HTTP|minutes_1|returncode/);
    });
  }

  it("keeps operator guidance in chat even with a technical status in the detail", async () => {
    const st = await recover(404, { rejected: true });
    assert.match(st.chatHint, /운영자/);
    assert.doesNotMatch(st.chatHint, /다시|HTTP|minutes_1|returncode/);
  });

  it("does not infer rejection from a legacy HTTP detail", async () => {
    const st = await recover(404);
    const cta = transcriptFailureCTA(st.recovery?.phase, st.recoveryLine, st.recovery);
    assert.equal(cta?.showDocRetry, true);
    assert.doesNotMatch(st.chatHint, /HTTP|returncode|minutes_1/);
  });

  for (const code of ["transcribe", "quota", "timeout", "unknown"]) {
    it(`keeps the document link for retryable ${code} failures`, async () => {
      const st = await recover(404, { action: "retry_rewrite", code });
      const cta = transcriptFailureCTA(st.recovery?.phase, st.recoveryLine, st.recovery);
      assert.equal(cta?.showDocRetry, true);
      assert.match(cta!.line, /다시 작성/);
      if (code === "quota") assert.match(cta!.line, /한도/);
      assert.match(st.chatHint, /다시 작성/);
    });
  }
});
