import assert from "node:assert/strict";
import { test } from "node:test";
import { sessionKind, sessionParticipants } from "./policy.ts";

test("sessionParticipants: 사업 회의에서 사업명과 같은 조직은 뺀다", () => {
  const s = {
    session_id: "s",
    project: "새벼리",
    index: { meeting_kind: "project", participants: [{ org: "새벼리" }] },
  };
  assert.equal(sessionKind(s), "새벼리");
  assert.equal(sessionParticipants(s), "");
});

test("sessionParticipants: 같은 조직만 빼고 다른 조직은 남긴다", () => {
  const s = {
    session_id: "s",
    project: "새벼리",
    index: { meeting_kind: "project", participants: [{ org: "새벼리" }, { org: "다른곳" }] },
  };
  assert.equal(sessionParticipants(s), "다른곳");
});

test("sessionParticipants: 사업 회의가 아니면 조직을 그대로 둔다", () => {
  const s = {
    session_id: "s",
    project: "새벼리",
    index: { meeting_kind: "ops", participants: [{ org: "새벼리" }] },
  };
  assert.equal(sessionParticipants(s), "새벼리");
});
