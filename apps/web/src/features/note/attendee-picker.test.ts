import assert from "node:assert/strict";
import { test } from "node:test";
import type { Session } from "../../types.ts";
import {
  attendeeKey, editAttendees, recentCombination, validAttendeeField, type Attendee, type Directory,
} from "./attendee-picker.ts";

const directory: Directory = {
  organization: "예시기관",
  people: [
    { department: "기획", name: "예시 가람", role: "담당" },
    { department: "기획", name: "예시 나래", role: "담당" },
    { department: "지원", name: "예시 나래", role: "팀장" },
    { department: "지원", name: "예시 보람" },
  ],
};

function insert(selected: Map<string, Attendee>, attendee: Attendee) {
  selected.set(attendeeKey(attendee), attendee);
}

test("selection preserves unrecognized and untouched legacy text when editing grouped lines", () => {
  const text = "직접 입력한 문장\r\n 예시기관： 예시 가람、 알려지지 않은 이름， 예시 나래  \r\n협력 기관: 기존 참석자";
  const model = editAttendees(text, directory);
  assert.equal(model.write(model.original), text);
  assert.deepEqual([...model.original.values()], [
    { org: "예시기관", name: "예시 가람 담당" },
    { org: "협력 기관", name: "기존 참석자" },
  ]);
  const changed = new Map(model.original);
  changed.delete(attendeeKey({ org: "예시기관", name: "예시 가람 담당" }));
  insert(changed, { org: "예시기관", name: "예시 보람" });
  insert(changed, { org: "협력 기관", name: "추가 참석자" });
  assert.equal(model.write(changed),
    "직접 입력한 문장\r\n 예시기관： 알려지지 않은 이름， 예시 나래, 예시 보람  \r\n협력 기관: 기존 참석자, 추가 참석자");
});

test("external attendees still group, deduplicate and can be removed with an empty directory", () => {
  const model = editAttendees("직접 입력한 문장\n", null);
  const next = new Map(model.original);
  insert(next, { org: "외부 기관", name: "첫 참석자" });
  insert(next, { org: "외부 기관", name: "둘째 참석자" });
  insert(next, { org: "외부 기관", name: "둘째 참석자" });
  const saved = model.write(next);
  assert.equal(saved, "직접 입력한 문장\n외부 기관: 첫 참석자, 둘째 참석자");
  const reopened = editAttendees(saved, null);
  assert.equal(reopened.write(new Map()), "직접 입력한 문장\n");
  for (const invalid of ["이름, 추가", "이름，추가", "이름: 추가", "이름\n추가", "\u2028"]) {
    assert.equal(validAttendeeField(invalid, 60), false);
  }
});

test("recent combinations match only current internal people with a unique name or exact saved label", () => {
  const session: Session = {
    session_id: "prior", status: "completed", created_at: "2026-11-01",
    index: { participants: [
      { org: "예시기관", names: ["예시 가람", "예시 나래", "예시 보람", "전 직원", "예시 가람 담당"] },
      { org: "예시기관 외부", names: ["예시 나래 팀장"] },
      { org: "외부 기관", names: ["외부 참석자"] },
    ] },
  };
  const recent = recentCombination(session, directory, "current", "2026-11-30");
  assert.deepEqual(recent?.people, [
    { org: "예시기관", name: "예시 가람 담당" },
    { org: "예시기관", name: "예시 보람" },
  ]);
  const existing = editAttendees("예시기관: 예시 가람\n외부 기관: 외부 참석자", directory);
  const selected = new Map(existing.original);
  for (const person of recent?.people ?? []) insert(selected, person);
  assert.equal(existing.write(selected), "예시기관: 예시 가람, 예시 보람\n외부 기관: 외부 참석자");
  assert.equal(recentCombination(session, directory, "prior", "2026-11-30"), null);
  assert.equal(recentCombination({ ...session, participants_status: "planned" }, directory, "current", "2026-11-30"), null);
  assert.equal(recentCombination({ ...session, status: "recording" }, directory, "current", "2026-11-30"), null);
  assert.equal(recentCombination(session, directory, "current", "2026-10-30"), null);
});
