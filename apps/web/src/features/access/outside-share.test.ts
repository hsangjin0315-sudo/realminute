import { it } from "node:test";
import assert from "node:assert/strict";
import { changeMeetingShare } from "./access-store.ts";
import { ApiError } from "../../lib/api.ts";

it("starts a share with the chosen version and period and stops it with none", async () => {
  const sent: unknown[] = [];
  const sender = async <T>(_url: string, payload: unknown) => {
    sent.push(payload);
    return { ok: true, grants: [] } as T;
  };
  await changeMeetingShare("s1", "person-id-001", { days: 14, version: 3 }, sender);
  await changeMeetingShare("s1", "person-id-001", null, sender);
  assert.deepEqual(sent, [
    { session_id: "s1", user: "person-id-001", role: "outside", days: 14, version: 3 },
    { session_id: "s1", user: "person-id-001", role: "outside", days: 0 },
  ]);
});

it("asks before a share shows carried-over content to a new person", async () => {
  const sent: unknown[] = [];
  const sender = async <T>(_url: string, payload: unknown) => {
    sent.push(payload);
    if (!(payload as { confirm_viewers?: true }).confirm_viewers) {
      throw new ApiError("new viewers", 409, { block: "new_viewers" });
    }
    return { ok: true, grants: [] } as T;
  };
  assert.equal(await changeMeetingShare("s1", "person-id-001", { days: 7, version: 1 }, sender, async () => false), null);
  assert.equal(sent.length, 1);
  assert.deepEqual(await changeMeetingShare("s1", "person-id-001", { days: 7, version: 1 }, sender, async () => true), []);
});
