import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { reg } from "../../registry.ts";
import { pollJob } from "../new/flow.ts";
import { flowStore } from "../new/flow-store.ts";
import { wsOp, wsStore } from "./workspace-store.ts";

const initial = structuredClone(wsStore().get());
const initialFlow = structuredClone(flowStore.get());
const originalPast = reg.past;
const windowDescriptor = Object.getOwnPropertyDescriptor(globalThis, "window");
const timers = new Map<number, () => void>();
const followed: Promise<void>[] = [];
let timerId = 0;

beforeEach(() => {
  timers.clear();
  followed.length = 0;
  timerId = 0;
  wsStore().set({
    ...structuredClone(initial), sid: "synthetic-peer-meeting", currentVersion: 2,
    chatDraft: "완료 후 다시 보낼 수정 요청입니다.",
  });
  flowStore.set({ ...structuredClone(initialFlow), recordingSid: "synthetic-other-meeting", mode: "uploading" });
  Object.defineProperty(globalThis, "window", { configurable: true, value: {
    setTimeout: (callback: () => void) => {
      const id = ++timerId;
      timers.set(id, callback);
      return id;
    },
    clearTimeout: (id: number) => { timers.delete(id); },
  } });
  reg.past = { ...reg.past, refreshSessions: async () => {} };
  mock.method(wsOp(), "refreshDoc", async () => {});
  mock.method(reg.flow, "pollJob", (jobId: string, background?: boolean) => {
    const pending = pollJob(jobId, background ? -1 : undefined);
    followed.push(pending);
    return pending;
  });
});

afterEach(() => {
  mock.restoreAll();
  wsStore().set(structuredClone(initial));
  flowStore.set(structuredClone(initialFlow));
  reg.past = originalPast;
  if (windowDescriptor) Object.defineProperty(globalThis, "window", windowDescriptor);
  else Reflect.deleteProperty(globalThis, "window");
  timers.clear();
});

function advancePoll() {
  const next = timers.entries().next().value;
  assert.ok(next, "the discovered job must have a scheduled status read");
  timers.delete(next[0]);
  next[1]();
}

describe("peer revision completion", () => {
  for (const [activeStage, terminalStage] of [
    ["queued", "review_pending"],
    ["authoring", "review_pending"],
    ["authoring", "failed"],
    ["authoring", "cancelled"],
  ]) {
    it(`unlocks after ${activeStage} becomes ${terminalStage} between recovery reads`, async () => {
      let recoveryReads = 0;
      let sessionStage = "review_pending";
      const jobIds: (string | null)[] = [];
      const draft = wsStore().get().chatDraft;
      const dock = structuredClone(flowStore.get());
      mock.method(globalThis, "fetch", async (url: string) => {
        const u = new URL(String(url), "http://localhost");
        if (u.pathname.endsWith("/session")) {
          return Response.json({ session: { review_stage: sessionStage, minutes_current_version: 2 } });
        }
        if (u.pathname.endsWith("/recovery/status")) {
          recoveryReads += 1;
          return Response.json(recoveryReads === 1
            ? { ok: true, reason_code: "active_job", job_id: "synthetic-peer-job", phase: activeStage }
            : { ok: true, phase: sessionStage });
        }
        if (u.pathname.endsWith("/job")) {
          jobIds.push(u.searchParams.get("job_id"));
          if (terminalStage === "cancelled") sessionStage = "cancelled";
          return Response.json({ ok: true, job: {
            session_id: "synthetic-peer-meeting", stage: terminalStage, result: {},
          } });
        }
        return Response.json({ ok: true, messages: [], segments: [] });
      });

      await wsOp().refreshChat();
      assert.equal(wsStore().get().chatDisabled, true);
      assert.equal(wsStore().get().sendDisabled, true);
      assert.match(wsStore().get().chatHint, /작업이 진행 중입니다/);
      assert.equal(wsStore().get().lastJobStage, activeStage);
      assert.equal(wsStore().get().chatDraft, draft);
      assert.equal(followed.length, 1);
      assert.equal(recoveryReads, 1);

      await wsOp().refreshRecoveryStatus();
      assert.equal(recoveryReads, 2);
      assert.notEqual(wsStore().get().recovery?.reason_code, "active_job");
      advancePoll();
      await followed[0];
      await wsOp().refreshChat();
      await wsOp().refreshChat();

      assert.deepEqual(jobIds, ["synthetic-peer-job"]);
      assert.equal(wsStore().get().lastJobStage, terminalStage);
      assert.equal(wsStore().get().work, null);
      assert.equal(wsStore().get().chatDisabled, false);
      assert.equal(wsStore().get().sendDisabled, false);
      assert.equal(wsStore().get().cancelVisible, false);
      assert.doesNotMatch(wsStore().get().chatHint, /작업이 진행 중입니다/);
      assert.equal(wsStore().get().chatDraft, draft);
      assert.deepEqual(flowStore.get(), dock);
      assert.equal(followed.length, 1);
      assert.equal(timers.size, 0);
    });
  }

  it("follows the known job while an earlier active-job lookup is still pending", async () => {
    let sessionStage = "authoring";
    let recoveryReads = 0;
    let releaseLookup!: (response: Response) => void;
    const lookup = new Promise<Response>((resolve) => { releaseLookup = resolve; });
    mock.method(globalThis, "fetch", async (url: string) => {
      const path = new URL(String(url), "http://localhost").pathname;
      if (path.endsWith("/session")) {
        return Response.json({ session: { review_stage: sessionStage, minutes_current_version: 2 } });
      }
      if (path.endsWith("/recovery/status")) {
        recoveryReads += 1;
        if (recoveryReads === 1) return lookup;
        return Response.json(recoveryReads === 2
          ? { ok: true, reason_code: "active_job", job_id: "synthetic-overlap-job", phase: "authoring" }
          : { ok: true, phase: "review_pending" });
      }
      if (path.endsWith("/job")) {
        return Response.json({ ok: true, job: {
          session_id: "synthetic-peer-meeting", stage: "review_pending", result: {},
        } });
      }
      return Response.json({ ok: true, messages: [], segments: [] });
    });

    try {
      await wsOp().refreshInputMode();
      assert.equal(recoveryReads, 1);
      sessionStage = "review_pending";
      await wsOp().refreshInputMode();
      assert.equal(wsStore().get().chatDisabled, true);
      assert.equal(followed.length, 1);
    } finally {
      releaseLookup(Response.json({ ok: true, phase: "review_pending" }));
    }
    advancePoll();
    await followed[0];
    await wsOp().refreshChat();
    assert.equal(wsStore().get().lastJobStage, "review_pending");
    assert.equal(wsStore().get().chatDisabled, false);
    assert.equal(wsStore().get().sendDisabled, false);
    assert.equal(timers.size, 0);
  });

  it("discards a peer job discovered after another meeting is selected", async () => {
    let releaseRecovery!: (response: Response) => void;
    let recoveryStarted!: () => void;
    const recovery = new Promise<Response>((resolve) => { releaseRecovery = resolve; });
    const started = new Promise<void>((resolve) => { recoveryStarted = resolve; });
    mock.method(globalThis, "fetch", async (url: string) => {
      const path = new URL(String(url), "http://localhost").pathname;
      if (path.endsWith("/session")) {
        return Response.json({ session: { review_stage: "review_pending", minutes_current_version: 2 } });
      }
      if (path.endsWith("/recovery/status")) {
        recoveryStarted();
        return recovery;
      }
      return Response.json({ ok: true });
    });

    const pending = wsOp().refreshInputMode();
    await started;
    wsStore().set({ ...structuredClone(initial), sid: "synthetic-next-meeting", chatDraft: "다른 회의의 입력입니다." });
    const selected = structuredClone(wsStore().get());
    releaseRecovery(Response.json({
      ok: true, reason_code: "active_job", job_id: "synthetic-stale-job", phase: "authoring",
    }));
    await pending;
    assert.deepEqual(wsStore().get(), selected);
    assert.equal(followed.length, 0);
    assert.equal(timers.size, 0);
  });
});
