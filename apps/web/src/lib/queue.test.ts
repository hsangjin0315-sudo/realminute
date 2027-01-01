// 대기 순번 표시(queueText)와 목록 행 문구에 붙는 순번 시험.
import assert from "node:assert/strict";
import { test } from "node:test";
import { describeSession, queueAhead, queueText } from "./policy.ts";

test("queueText: 순번과 앞선 작업 수(실행 중 포함)를, 대기가 아니면 빈 문자열", () => {
  // 앞선 수 = (순번 - 1) + 차선에서 실행 중인 1건
  assert.equal(queueText({ lane: "transcribe", position: 1, depth: 2, running: true }), "대기 1번째 · 앞: 전사 1건");
  assert.equal(queueText({ lane: "transcribe", position: 2, depth: 2, running: true }), "대기 2번째 · 앞: 전사 2건");
  assert.equal(queueText({ lane: "author", position: 2, depth: 2, running: false }), "대기 2번째 · 앞: 작성 1건");
  assert.equal(queueText({ lane: "publish", position: 3, depth: 5, ahead: 3 }), "대기 3번째 · 앞: 반영 3건");
  assert.equal(queueText({ lane: "transcribe", position: 1, depth: 1, running: false }), "대기 1번째");
  assert.equal(queueText(null), "");
  assert.equal(queueText({ lane: "transcribe", position: 0, depth: 2 }), "");
});

test("queueAhead: 서버가 준 값을 우선, 없으면 순번과 실행 여부로 계산", () => {
  assert.equal(queueAhead({ position: 3, running: true }), 3);
  assert.equal(queueAhead({ position: 3, running: false }), 2);
  assert.equal(queueAhead({ position: 3, ahead: 1, running: true }), 1);
  assert.equal(queueAhead({ position: 0, running: true }), 0);
});

test("describeSession: 대기 중인 작업은 순번을 앞에 붙인다", () => {
  const base = { session_id: "s", status: "completed", duration_seconds: 120 };
  assert.equal(describeSession(base), "녹음 완료");
  const waiting = { ...base, queue: { lane: "transcribe", position: 2, depth: 2, running: true } };
  assert.equal(describeSession(waiting), "대기 2번째 · 앞: 전사 2건 · 녹음 완료");
});
