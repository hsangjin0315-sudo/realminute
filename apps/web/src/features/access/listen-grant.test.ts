import { it } from "node:test";
import assert from "node:assert/strict";
import { changeMeetingGrant } from "./access-store.ts";

it("sends the listening permission only with a view share that allows it", async () => {
  const sent: unknown[] = [];
  const sender = async <T>(_url: string, payload: unknown) => {
    sent.push(payload);
    return { ok: true, grants: [] } as T;
  };
  await changeMeetingGrant("s1", "group", "team-a", "viewer", sender, true);
  await changeMeetingGrant("s1", "user", "viewer-id-002", "viewer", sender, false);
  await changeMeetingGrant("s1", "user", "editor-id-003", "editor", sender, true);
  assert.deepEqual(sent, [
    { session_id: "s1", group: "team-a", role: "viewer", listen: true },
    { session_id: "s1", user: "viewer-id-002", role: "viewer" },
    { session_id: "s1", user: "editor-id-003", role: "editor" },
  ]);
});
