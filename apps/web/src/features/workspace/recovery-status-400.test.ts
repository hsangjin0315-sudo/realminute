import { afterEach, test, mock } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { wsOp, wsStore } from "./workspace-store.ts";

const initial = structuredClone(wsStore().get());
afterEach(() => { mock.restoreAll(); wsStore().set(structuredClone(initial)); });

test("a failed recovery-status refresh keeps transcript-low guidance and the retry recovers it", async () => {
  const line = "분량이 부족합니다. 그대로 작성하거나 다시 전사하세요.";
  wsStore().set({ sid: "meeting-low", currentVersion: 1,
    recovery: { phase: "transcript_low", action: "transcript_check", action_detail: line },
    recoveryLine: line, recoveryDetail: "", recoveryStatusError: false, reviewResume: false, transcriptCheck: true });
  mock.method(globalThis, "fetch", async () => Response.json({ ok: false, error: "synthetic status outage" }, { status: 500 }));
  await wsOp().refreshRecoveryStatus();
  const kept = wsStore().get();
  assert.equal(kept.transcriptCheck, true);
  assert.equal(kept.recoveryLine, line);
  assert.equal(kept.reviewResume, false);
  assert.equal(kept.recovery?.action, "transcript_check");
  assert.equal(kept.recoveryStatusError, true);
  assert.ok(kept.recoveryDetail.length > 0);
  mock.restoreAll();
  // The "다시 확인" retry button in DocPane calls this same op.
  mock.method(globalThis, "fetch", async () => Response.json({ phase: "transcript_low", action: "transcript_check", action_detail: line }));
  await wsOp().refreshRecoveryStatus();
  const back = wsStore().get();
  assert.equal(back.transcriptCheck, true);
  assert.equal(back.recoveryLine, line);
  assert.equal(back.recoveryDetail, "");
  assert.equal(back.recoveryStatusError, false);
});

test("the transcript-low callout keeps its guidance and buttons and wires retry to refreshRecoveryStatus", () => {
  const src = readFileSync(new URL("./TranscriptDecision.tsx", import.meta.url), "utf8");
  const start = src.indexOf("export function TranscriptDecision");
  assert.ok(start >= 0);
  const callout = src.slice(start);
  assert.ok(callout.includes("대화 언어를 바꿔 다시 전사"), "guidance line stays");
  assert.ok(callout.includes("onTranscriptDecision"), "decision buttons stay");
  assert.ok(callout.includes("ws.recoveryStatusError"), "retry shows only after a failed refresh");
  assert.match(callout, /<button[^>]*onClick=\{\(\) => void op\.refreshRecoveryStatus\(\)\}/, "retry button retries the failed status read");
});
