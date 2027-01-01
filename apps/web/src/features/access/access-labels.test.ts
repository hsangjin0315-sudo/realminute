import { test } from "node:test";
import assert from "node:assert/strict";
import { auditLine, meetingLine, personName, type AccessNames } from "./access-labels.ts";
import type { AuditEvent } from "./access-store.ts";

const ACTOR = "local:11111111-aaaa";
const OTHER = "local:22222222-bbbb";
const SEEN = "20261224_100000_meeting";
const HIDDEN = "20261224_110000_meeting";
const names: AccessNames = {
  readable: new Map([[SEEN, { title: "합성 점검 회의", date: "2026-12-24" }]]),
  allRows: new Map([[HIDDEN, { date: "2026-12-23", recorder: "합성 녹음자" }]]),
  people: new Map([[OTHER, "합성 동료"]]),
  projects: new Map([["app-0123456789ab", "합성 사업"]]),
};
const events: Record<string, AuditEvent> = {
  "viewable meeting": { actor: ACTOR, actor_name: "합성 관리자", action: "access/grant", session_id: SEEN, subject: { user: OTHER }, role: "viewer" },
  "meeting without view": { actor: ACTOR, action: "minutes/html", session_id: HIDDEN },
  "deleted meeting": { actor: ACTOR, action: "delete", session_id: "9f2c0d1e9f2c0d1e" },
  "project member": { actor: ACTOR, action: "project/member/add", session_id: "", project: "app-0123456789ab", subject: { user: OTHER } },
  "account": { actor: ACTOR, action: "auth/user/suspend", session_id: OTHER },
  "nameless subject": { actor: ACTOR, action: "access/revoke", session_id: SEEN, subject: { user: "user-raw-77" } },
  "unknown action": { actor: ACTOR, action: "zeta/unknown", session_id: SEEN, sha256: "abcdef0123456789" },
};
const IDS = /local:|\d{8}_\d{6}|app-[0-9a-f]{6}|9f2c0d1e|abcdef01|[a-z]+\/[a-z]+/;
const flat = (line: ReturnType<typeof auditLine>) => [line.who, line.action, line.target, ...line.detail].join(" | ");

for (const [label, event] of Object.entries(events)) {
  test(`${label}: no identifier without developer mode`, () => {
    const line = auditLine(event, names, false);
    assert.doesNotMatch(flat(line), IDS);
    assert.equal(line.ids, "");
  });
  test(`${label}: developer mode shows the recorded identifiers`, () => {
    const { ids } = auditLine(event, names, true);
    for (const id of [event.actor, event.action, event.session_id, event.subject?.user, event.sha256?.slice(0, 8)]) {
      if (id) assert.ok(ids.includes(id), `${id} missing from ${ids}`);
    }
  });
}

test("lines name people, meetings and actions in words", () => {
  assert.match(flat(auditLine(events["viewable meeting"], names, false)), /합성 관리자 \| 권한 추가 \| 합성 점검 회의 · 2026-12-24 \| 합성 동료 \| 열람/);
  assert.match(flat(auditLine(events["meeting without view"], names, false)), /제목을 볼 수 없는 회의 · 2026-12-23 · 녹음 합성 녹음자/);
  assert.match(flat(auditLine(events["deleted meeting"], names, false)), /삭제되었거나 찾을 수 없는 회의/);
  assert.match(flat(auditLine(events["project member"], names, false)), /프로젝트 구성원 추가 \| 합성 사업 \| 합성 동료/);
  assert.match(flat(auditLine(events["account"], names, false)), /계정 정지 \| 합성 동료/);
});

test("a version shows only when it is a number", () => {
  const read = (version: string) => auditLine({ actor: ACTOR, action: "minutes", session_id: SEEN, version }, names, false).detail;
  assert.deepEqual(read("3"), ["판본 3"]);
  assert.deepEqual(read("current"), []);
});

test("meeting line never takes a title from a meeting the viewer cannot read", () => {
  assert.equal(meetingLine(HIDDEN, names), "제목을 볼 수 없는 회의 · 2026-12-23 · 녹음 합성 녹음자");
});

test("a person is shown by name, never by the id standing in for one", () => {
  assert.equal(personName(OTHER, OTHER, false), "이름 없는 계정 (2-bbbb)");
  assert.equal(personName(OTHER, OTHER, true), OTHER);
  assert.equal(personName(OTHER, "합성 동료", false), "합성 동료");
  assert.equal(personName("", "", false), "-");
});

test("two nameless accounts read differently, in grants and in the audit log", () => {
  const ids = ["oidc|viewer-0001", "oidc|stranger-0001"];
  assert.deepEqual(ids.map((id) => personName(id, null, false)),
    ["이름 없는 계정 (oidc|viewer-0001)", "이름 없는 계정 (oidc|stranger-0001)"]);
  const who = ids.map((actor) => auditLine({ actor, action: "access/grant", session_id: SEEN }, names, false).who);
  assert.notEqual(who[0], who[1]);
});
