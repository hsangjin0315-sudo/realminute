// 진행 도넛이 목록에 나갔다 돌아와도 비지 않는다: 같은 회의를 다시 열면 마지막 진행을 바로 보인다.
import { afterEach, test, mock } from "node:test";
import assert from "node:assert/strict";
import { wsOp, wsStore } from "./workspace-store.ts";

const initial = structuredClone(wsStore().get());
afterEach(() => { mock.restoreAll(); wsStore().set(structuredClone(initial)); });

const running = { startedAt: 1_000, kind: "new" as const, progress: { done: 3, total: 10 }, text: "" };

test("reopening a meeting shows its last running progress before the next poll", () => {
  mock.method(globalThis, "fetch", async () => Response.json({ ok: true }));
  wsOp().bind("synthetic-a");
  wsOp().onStageChange("running", running);
  wsOp().bind("synthetic-b");
  assert.equal(wsStore().get().lastJobStage, "", "another meeting starts empty");
  wsOp().bind("synthetic-a");
  assert.equal(wsStore().get().lastJobStage, "running");
  assert.deepEqual(wsStore().get().work?.progress, { done: 3, total: 10 });
});

test("a finished job is not shown again on reopen", () => {
  mock.method(globalThis, "fetch", async () => Response.json({ ok: true }));
  wsOp().bind("synthetic-c");
  wsOp().onStageChange("running", running);
  wsOp().onStageChange("review_pending", running);
  wsOp().bind("synthetic-d");
  wsOp().bind("synthetic-c");
  assert.equal(wsStore().get().lastJobStage, "");
  assert.equal(wsStore().get().work, null);
});

test("an accepted minutes job appears while the meeting itself is idle", async () => {
  const session = {
    session_id: "synthetic-queued", review_stage: "idle",
    queue: { phase: "minutes", stage: "queued", job_id: "synthetic-job" },
  };
  mock.method(globalThis, "fetch", async () => Response.json({ session }));
  wsStore().set({ sid: session.session_id });
  await wsOp().refreshInputMode();
  assert.equal(wsStore().get().lastFetchStage, "queued");
  assert.equal(wsStore().get().chatSettled, false);
  session.queue.phase = "ingest";
  await wsOp().refreshInputMode();
  assert.equal(wsStore().get().lastFetchStage, "idle");
});
