// 줄 서 있는 작업의 순번이 목록 행·상세 머리글에 닿고 주기 조회를 살린다 (#187).
import assert from "node:assert/strict";
import { test } from "node:test";
import { describeSession } from "../../lib/policy.ts";
import { applyJobQueue, isLive, pastStore } from "./past-store.ts";

test("isLive: 끝난 회의라도 줄을 서 있으면 진행 중으로 보고 다시 읽는다", () => {
  const idle = { session_id: "s", status: "completed", duration_seconds: 120 };
  assert.equal(isLive(idle), false);
  const waiting = { ...idle, queue: { lane: "transcribe", position: 2, depth: 2, running: true } };
  assert.equal(isLive(waiting), true);
  assert.equal(describeSession(waiting), "대기 2번째 · 앞: 전사 2건 · 녹음 완료");
  const done = { ...idle, queue: { lane: "transcribe", position: 0, depth: 0, running: true } };
  assert.equal(isLive(done), false);
});

test("applyJobQueue: 순번이 바뀌어도 단계는 그대로 행·머리글에만 닿는다", () => {
  const row = { session_id: "q", status: "completed", duration_seconds: 120 };
  pastStore.set({ sessions: [row], selected: { ...row }, total: 1 });
  try {
    applyJobQueue("q", { lane: "author", position: 2, depth: 2, running: true });
    const st = pastStore.get();
    assert.equal(st.sessions[0].queue?.position, 2);
    assert.equal(st.selected?.queue?.position, 2);
    assert.equal(st.selected?.review_stage, undefined);
    assert.equal(isLive(st.sessions[0]), true);
    assert.equal(describeSession(st.selected), "대기 2번째 · 앞: 작성 2건 · 녹음 완료");
    // 앞 작업이 끝나 순번이 당겨져도 단계는 그대로다.
    applyJobQueue("q", { lane: "author", position: 1, depth: 1, running: true });
    const advanced = pastStore.get();
    assert.equal(advanced.sessions[0].queue?.position, 1);
    assert.equal(advanced.selected?.queue?.position, 1);
    assert.equal(advanced.selected?.review_stage, undefined);
    assert.equal(describeSession(advanced.selected), "대기 1번째 · 앞: 작성 1건 · 녹음 완료");
  } finally {
    pastStore.set({ sessions: [], selected: null, total: 0 });
  }
});

test("applyJobQueue: 모르는 회의·빈 값은 목록을 건드리지 않는다", () => {
  const row = { session_id: "kept", status: "completed", duration_seconds: 120 };
  pastStore.set({ sessions: [row], selected: null, total: 1 });
  try {
    applyJobQueue("unknown", { lane: "author", position: 1 });
    applyJobQueue(null, { lane: "author", position: 1 });
    const st = pastStore.get();
    assert.equal(st.sessions.length, 1);
    assert.equal(st.sessions[0].queue, undefined);
  } finally {
    pastStore.set({ sessions: [], selected: null, total: 0 });
  }
});

test("publish completion clears its queue without erasing a waiting minutes job", () => {
  const initial = pastStore.get();
  const row = { session_id: "demo-publish-clear", status: "completed" };
  pastStore.set({ sessions: [{ ...row }], selected: { ...row }, total: 1 });
  try {
    applyJobQueue(row.session_id, { lane: "publish", position: 1 }, "publish");
    applyJobQueue(row.session_id, null, "publish");
    assert.equal(pastStore.get().sessions[0].queue, null);
    assert.equal(pastStore.get().selected?.queue, null);
    applyJobQueue(row.session_id, { lane: "author", position: 2 });
    applyJobQueue(row.session_id, null, "publish");
    assert.equal(pastStore.get().sessions[0].queue?.lane, "author");
    assert.equal(pastStore.get().sessions[0].queue?.position, 2);
    assert.equal(pastStore.get().selected?.queue?.lane, "author");
    assert.equal(pastStore.get().selected?.queue?.position, 2);
  } finally {
    pastStore.set(initial);
  }
});
