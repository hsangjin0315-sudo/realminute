import { test } from "node:test";
import assert from "node:assert/strict";
import { sessionOwner, sessionOwnerShort, stoppedByText } from "../../lib/policy.ts";
import { formatPerson, loadMeetingAccess } from "./access-store.ts";

const ID = "local:00000000-0000-4000-8000-000000000001";

test("people are shown by display name, never by account id", () => {
  const named = { session_id: "a", owner: ID, owner_name: "시험 관리자" };
  const unnamed = { session_id: "a", owner: ID };
  const stopped = (name: string) => ({ session_id: "a", stopped_by: { id: ID, name }, stopped_by_owner: false });

  assert.equal(sessionOwner(named), "시험 관리자");
  assert.equal(sessionOwnerShort(named), "시험 관리자");
  assert.equal(formatPerson(ID, "시험 관리자"), "시험 관리자");
  assert.equal(sessionOwner(unnamed), "");
  assert.equal(sessionOwnerShort(unnamed), "");
  assert.equal(formatPerson(ID, ""), "이름 없음");
  assert.equal(formatPerson(null, null), "-");
  assert.match(stoppedByText(stopped("시험 관리자")), /시험 관리자님이 녹음을 끝냈습니다/);
  assert.equal(stoppedByText(stopped("")), "녹음 기기와 연결이 끊겨 다른 사람이 녹음을 끝냈습니다.");
});

test("the access dialog keeps the recorder's display name from the server", async () => {
  const data = await loadMeetingAccess("a", async <T>() =>
    ({ ok: true, session_id: "a", owner: ID, owner_name: "시험 관리자", grants: [] }) as T);
  assert.equal(data.owner_name, "시험 관리자");
});
