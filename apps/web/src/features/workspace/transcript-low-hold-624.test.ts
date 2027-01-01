// Issue 624 follow-up: an empty-transcript hold (non-silent audio) must expose
// a hold-cancel exit and memo-only authoring, wired to the implemented endpoints.
import assert from "node:assert/strict";
import { afterEach, mock, test } from "node:test";
import { readFileSync } from "node:fs";
import { CANCELLABLE_STAGES } from "../../lib/policy.ts";
import { wsOp, wsStore } from "./workspace-store.ts";
import { emptyNote } from "./review-gate.ts";

const initial = structuredClone(wsStore().get());
afterEach(() => {
  mock.restoreAll();
  wsStore().set(structuredClone(initial));
});

function showHold(sid = "demo-low-624") {
  const line = "녹음에서 들을 말을 찾지 못했습니다.";
  wsStore().set({ ...structuredClone(initial), sid,
    lastFetchStage: "transcript_low", lastJobStage: "transcript_low",
    recovery: { phase: "transcript_low", action: "transcript_check", action_detail: line },
    recoveryLine: line, transcriptCheck: true });
}

function cancelResponse(path: string, stage = "cancelled"): Response {
  if (path.endsWith("/cancel")) return Response.json({ ok: true, stage });
  if (path.endsWith("/recovery/status")) return Response.json({ phase: "recorded", action: "transcribe" });
  if (path.endsWith("/chat")) return Response.json({ messages: [] });
  if (path.endsWith("/session")) return Response.json({ session: { review_stage: stage } });
  throw new Error(`Unexpected request: ${path}`);
}

function responseGate() {
  let release!: (response: Response) => void;
  let started!: () => void;
  const response = new Promise<Response>((resolve) => { release = resolve; });
  const requested = new Promise<void>((resolve) => { started = resolve; });
  return { response, requested, release, started };
}

test("hold 624: transcript_low is cancellable so the hold-cancel exit stays visible", () => {
  assert.ok(CANCELLABLE_STAGES.has("transcript_low"));
});

test("hold 624: transcript-low callout exposes hold cancel and memo-only actions", () => {
  const src = readFileSync(new URL("./TranscriptDecision.tsx", import.meta.url), "utf8");
  const start = src.indexOf("export function TranscriptDecision");
  assert.ok(start >= 0);
  const callout = src.slice(start);
  assert.ok(callout.includes("작성 취소"), "hold-cancel exit is offered");
  assert.ok(callout.includes("onWorkspaceCancel"), "hold cancel is wired to the cancel endpoint");
  assert.ok(callout.includes("메모만으로 작성"), "memo-only authoring is offered");
  assert.ok(callout.includes("memoOnly: true"), "memo-only is wired to the transcribe endpoint");
  assert.ok(callout.includes("onTranscriptDecision"), "existing transcript decisions stay");
});

test("hold 624: detail header offers memo-only for a non-silent transcript_low hold", () => {
  const src = readFileSync(new URL("../past/MeetingNotices.tsx", import.meta.url), "utf8");
  assert.ok(src.includes('review_stage === "transcript_low"'), "held state is recognised");
  assert.ok(src.includes("memoOnly: true"), "memo-only is wired to the transcribe endpoint");
  assert.ok(src.includes("메모만으로 작성"), "memo-only action is offered");
});

test("cancelling a displayed hold removes its callout and restores create without rebinding", async () => {
  showHold();
  const requests: URL[] = [];
  mock.method(globalThis, "fetch", async (url: string, options?: RequestInit) => {
    const u = new URL(String(url), "http://localhost");
    requests.push(u);
    if (u.pathname.endsWith("/cancel")) {
      assert.deepEqual(JSON.parse(String(options?.body)), { session_id: "demo-low-624" });
    }
    return cancelResponse(u.pathname);
  });
  assert.equal(emptyNote("cancelled", wsStore().get().transcriptCheck, false).offerMake, false);
  await wsOp().onWorkspaceCancel();
  const s = wsStore().get();
  assert.equal(s.sid, "demo-low-624");
  assert.equal(s.lastFetchStage, "cancelled");
  assert.equal(s.transcriptCheck, false, "DocPane no longer renders the hold or its actions");
  assert.equal(s.recoveryLine, "");
  assert.equal(s.recoveryDetail, "");
  assert.equal(s.recoveryStatusError, false);
  assert.equal(s.cancelBusy, false);
  assert.equal(emptyNote(s.lastFetchStage, s.transcriptCheck, false).offerMake, true);
  assert.equal(requests.filter((u) => u.pathname.endsWith("/recovery/status")
    && u.searchParams.get("session_id") === s.sid).length, 1);
});

for (const status of [409, 503]) {
  test(`a rejected hold cancellation (${status}) preserves the hold and reports the error`, async () => {
    showHold();
    const before = wsStore().get();
    let recoveryReads = 0;
    mock.method(globalThis, "fetch", async (url: string) => {
      const path = new URL(String(url), "http://localhost").pathname;
      if (path.endsWith("/cancel")) return Response.json({ ok: false, error: "synthetic cancel failure" }, { status });
      if (path.endsWith("/recovery/status")) recoveryReads++;
      return cancelResponse(path, "transcript_low");
    });
    await wsOp().onWorkspaceCancel();
    const s = wsStore().get();
    assert.equal(s.transcriptCheck, true);
    assert.equal(s.recoveryLine, before.recoveryLine);
    assert.deepEqual(s.recovery, before.recovery);
    assert.equal(recoveryReads, 0);
    assert.equal(s.cancelBusy, false);
    assert.match(s.chatHint, status === 409 ? /이미 끝났거나 취소된 작업/ : /synthetic cancel failure/);
  });
}

for (const endpoint of ["/cancel", "/recovery/status", "/chat", "/session"]) {
  for (const returnToSameSession of [false, true]) {
    test(`late ${endpoint} cancellation response respects navigation (return=${returnToSameSession})`, async () => {
      showHold();
      const gate = responseGate();
      let requestCount = 0;
      mock.method(globalThis, "fetch", async (url: string) => {
        requestCount++;
        const path = new URL(String(url), "http://localhost").pathname;
        if (path.endsWith(endpoint)) {
          gate.started();
          return gate.response;
        }
        return cancelResponse(path);
      });
      const pending = wsOp().onWorkspaceCancel();
      await gate.requested;
      showHold("demo-other-624");
      if (returnToSameSession) showHold();
      wsStore().set({ chatHint: "Current visit", cancelBusy: true });
      const current = structuredClone(wsStore().get());
      const requestsBeforeRelease = requestCount;
      gate.release(cancelResponse(endpoint));
      await pending;
      assert.deepEqual(wsStore().get(), current, "late cleanup must not change the current visit");
      assert.equal(requestCount, requestsBeforeRelease, "the old cancellation starts no further refreshes");
    });
  }
}

test("an older recovery response cannot restore the hold after cancellation refreshes it", async () => {
  showHold();
  const held = wsStore().get().recovery;
  const gate = responseGate();
  let recoveryReads = 0;
  mock.method(globalThis, "fetch", async (url: string) => {
    const path = new URL(String(url), "http://localhost").pathname;
    if (path.endsWith("/recovery/status") && ++recoveryReads === 1) {
      gate.started();
      return gate.response;
    }
    return cancelResponse(path);
  });
  const oldRead = wsOp().refreshRecoveryStatus();
  await gate.requested;
  await wsOp().onWorkspaceCancel();
  assert.equal(wsStore().get().transcriptCheck, false);
  gate.release(Response.json(held));
  await oldRead;
  assert.equal(wsStore().get().transcriptCheck, false);
  assert.equal(wsStore().get().recoveryLine, "");
});

test("a failed post-cancel recovery read exposes retry, which removes the displayed hold", async () => {
  showHold();
  let failRecovery = true;
  mock.method(globalThis, "fetch", async (url: string) => {
    const path = new URL(String(url), "http://localhost").pathname;
    if (path.endsWith("/recovery/status") && failRecovery) {
      return Response.json({ ok: false, error: "synthetic recovery failure" }, { status: 503 });
    }
    return cancelResponse(path);
  });
  await wsOp().onWorkspaceCancel();
  assert.equal(wsStore().get().recoveryStatusError, true);
  assert.match(wsStore().get().recoveryDetail, /synthetic recovery failure/);
  assert.equal(wsStore().get().cancelBusy, false);
  failRecovery = false;
  await wsOp().refreshRecoveryStatus();
  assert.equal(wsStore().get().transcriptCheck, false);
  assert.equal(wsStore().get().recoveryLine, "");
  assert.equal(wsStore().get().recoveryDetail, "");
  assert.equal(wsStore().get().recoveryStatusError, false);
});
