import { test } from "node:test";
import assert from "node:assert/strict";
import { confirmedDate, heldDates, resolve, type Key } from "./form-rules.ts";

const bodies = [
  "# 가상 회의\n일시: 2026-12-21 10시\n장소: 가상실\n참석자: 가상팀",
  "# 2026-12-21 가상 회의\n- 목적: 협의\n2026-12-29로 순연 확정",
  "# 가상 회의\n- 제출 기한: 2026-12-30\n2026-12-29에 개최",
  "# 가상 회의\n일시: 2026-12-21\n- 목적: 협의 (2026-12-29로 순연)",
  "# 2026-12-21 가상 회의\n- 안건: 본 회의 연기, 12월 29일 개최",
  "# 2026-12-21 가상 회의 (연기)",
  "# 2026-12-21 가상 회의\n회의를 미뤘습니다",
  "# 2026-12-21 가상 회의\n날짜를 옮겼습니다",
  "# 2026-12-21 가상 회의\n12.29에 개최합니다",
  "# 2026-12-21 가상 회의\n다음 달에 엽니다",
  "# 2026-12-21 가상 회의\n모레 다시 엽니다",
  "# 가상 회의\n일시: 2026-12-21\n## 비고\n회의는 2026-12-29로 순연되었습니다.",
  "# 가상 회의\n일시: 2026-12-21\n## 순연 안내\n2026-12-29",
  "# 가상 회의\n일시: 2026-12-21\n## 회의가 연기됨",
  "# 가상 회의\n## 변경 사항\n일시: 2026-12-29 14:00",
  "# 가상 회의\n2026년 1월 실적",
];
const rules: Key[] = ["date", "when", "place", "people", "title", "body", "custom", "empty"];

test("text-derived meeting date and time stay out of the form without a confirmed date", () => {
  for (const body of bodies) {
    const held = resolve(rules, body, heldDates(rules, {}, ""));
    assert.deepEqual(held.slice(0, 2), ["", ""], body);
    assert.deepEqual(held.slice(2), resolve(rules, body, {}).slice(2), body);
  }
});

test("a confirmed date fills only the date slot and typed values win", () => {
  for (const body of bodies) {
    assert.deepEqual(resolve(rules, body, heldDates(rules, {}, "2026-12-21")).slice(0, 2), ["2026-12-21", ""], body);
    const typed = { 0: "2026-12-29", 1: "2026-12-29 14시", 2: "직접 장소" };
    assert.deepEqual(resolve(rules, body, heldDates(rules, typed, "2026-12-21")).slice(0, 3), Object.values(typed), body);
  }
  assert.deepEqual(resolve(["date", "when"], bodies[0], heldDates(["date", "when"], { 0: "" }, "2026-12-21")), ["", ""]);
});

test("only an intact confirmation of this version that still matches the meeting date counts", () => {
  const confirmed = { version: 2, meeting_date: "2026-12-21", intact: true };
  assert.equal(confirmedDate(confirmed, 2, "2026-12-21"), "2026-12-21");
  assert.equal(confirmedDate(null, 2, "2026-12-21"), "");
  assert.equal(confirmedDate(confirmed, 3, "2026-12-21"), "");
  assert.equal(confirmedDate(confirmed, null, "2026-12-21"), "");
  assert.equal(confirmedDate({ ...confirmed, intact: false }, 2, "2026-12-21"), "");
  assert.equal(confirmedDate({ version: 2, meeting_date: "2026-12-21" }, 2, "2026-12-21"), "");
  assert.equal(confirmedDate(confirmed, 2, "2026-12-29"), "");
  assert.equal(confirmedDate(confirmed, 2, undefined), "");
  assert.equal(confirmedDate({ ...confirmed, meeting_date: null }, 2, undefined), "");
});
