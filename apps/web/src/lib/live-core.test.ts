// 상시 연결 판단 순수 함수 시험(node --test).
import { test } from "node:test";
import assert from "node:assert/strict";
import {
  PROBE_PATH, applySession, backoffMs, classifyProbe, fieldActivity, fieldHolders, initials, isLiveSummary, peopleOf, personColor,
  socketUrl, viewersOf, type Presence,
} from "./live-core.ts";

test("backoff grows to 15 s and stays there", () => {
  assert.deepEqual([0, 1, 2, 3, 4, 9].map(backoffMs), [1000, 2000, 4000, 8000, 15000, 15000]);
});

test("a failed probe means the meeting server is down unless this device is offline", () => {
  assert.equal(classifyProbe({ error: true }, false), "net");
  assert.equal(classifyProbe({ error: true }, true), "down");
  assert.equal(classifyProbe({ status: 530 }, true), "down");
  assert.equal(classifyProbe({ status: 502 }, true), "down");
  assert.equal(classifyProbe({ status: 404 }, true), "down");
  assert.equal(classifyProbe({ status: 200 }, true), "poll");
});

test("the down probe hits the documented polling endpoint the meetings mixin serves", () => {
  // 문서화된 호스트는 /healthz를 두지 않으므로(404) 상시 연결 확인은 회의 mixin이 주는
  // 조회 경로로 한다: 막힌 상시 연결 + 살아 있는 서버면 200이라 주기 조회(poll)가 된다.
  assert.equal(PROBE_PATH, "/api/meetings/live");
});

test("the live map keeps running sessions and drops finished ones", () => {
  let map = applySession({}, { session_id: "a", status: "recording", owner_name: "Demo Kim" });
  map = applySession(map, { session_id: "b", status: "completed", review_stage: "authoring" });
  assert.deepEqual(Object.keys(map).sort(), ["a", "b"]);
  map = applySession(map, { session_id: "a", status: "completed", review_stage: "review_pending" });
  assert.deepEqual(Object.keys(map), ["b"]);
  assert.equal(isLiveSummary({ session_id: "c", transcribe_status: "transcribing" }), true);
});

test("socket url follows the page scheme", () => {
  assert.equal(socketUrl({ protocol: "https:", host: "minutes.example.com" }), "wss://minutes.example.com/api/meetings/ws");
  assert.equal(socketUrl({ protocol: "http:", host: "127.0.0.1:8877" }), "ws://127.0.0.1:8877/api/meetings/ws");
});

const room: Presence = {
  online: ["Ana", "Ben"], editing: {},
  people: [
    { who: "me1", name: "Ana", color: 0, sid: "s1", field: "info:venue" },
    { who: "b22", name: "Ben", color: 3, sid: "s1", field: "" },
    { who: "b22", name: "Ben", color: 3, sid: "s1", field: "memo:b1-2" },
    { who: "c33", name: "Cy", color: 5, sid: "s2", field: "" },
    { who: "d44", name: "Dee", color: 1, sid: "", field: "" },
  ],
};

test("one avatar per person, showing the tab where they type, without me", () => {
  const people = peopleOf(room, "me1");
  assert.deepEqual(people.map((p) => [p.name, p.sid, p.field]), [["Ben", "s1", "memo:b1-2"], ["Cy", "s2", ""], ["Dee", "", ""]]);
});

test("boxes in the open meeting know who types in them; my own tabs are left out", () => {
  const held = fieldHolders(room, "s1", "me1");
  assert.deepEqual([...held.keys()], ["memo:b1-2"]);
  assert.equal(held.get("memo:b1-2")?.[0].color, 3);
  assert.equal(fieldHolders(room, null, "me1").size, 0);
  assert.deepEqual(viewersOf(room, "s1", "me1").map((p) => p.name), ["Ben"]);
});

test("avatar letters, colors and activity words", () => {
  assert.deepEqual(["김데모", "Demo Kim", "", "남궁데모"].map(initials), ["데모", "D", "?", "데모"]);
  assert.equal(personColor(11), "var(--c-p3)");
  assert.deepEqual(["", "minutes", "memo:b1", "info:venue"].map(fieldActivity),
    ["보는 중", "회의록 고치는 중", "메모 쓰는 중", "회의 정보 고치는 중"]);
});
