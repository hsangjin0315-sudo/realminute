import assert from "node:assert/strict";
import test from "node:test";
import { eraseMeeting, loadSnapshots, meetingName } from "./backup-api.ts";

const meeting = { id: "20260101_090000_meeting", title: "합성 회의", deleted_at: null, in_trash: true };

function fakeServer(reply: unknown) {
  const sent: { url: string; body?: unknown }[] = [];
  globalThis.fetch = (async (url: string, init?: RequestInit) => {
    sent.push({ url, body: init?.body ? JSON.parse(String(init.body)) : undefined });
    return Response.json(reply);
  }) as typeof fetch;
  return sent;
}

test("nothing is erased until the person confirms", async () => {
  const sent = fakeServer({ ok: true });
  assert.equal(await eraseMeeting(meeting, async () => false), null);
  assert.equal(sent.length, 0);
});

test("a confirmed erase names the meeting it was confirmed for", async () => {
  const sent = fakeServer({ ok: true, outcome: "done" });
  const asked: string[] = [];
  await eraseMeeting(meeting, async (name) => (asked.push(name), true));
  assert.deepEqual(asked, ["합성 회의"]);
  assert.deepEqual(sent.map((s) => s.body), [{ action: "purge", meeting_id: meeting.id, confirm: meeting.id }]);
});

test("a title the administrator may not see is not invented", () => {
  assert.equal(meetingName({ ...meeting, title: "" }), `제목 비공개 회의 (${meeting.id})`);
});

test("a refused request carries the server's reason", async () => {
  globalThis.fetch = (async () => Response.json({ ok: false, error: "백업은 관리자만 다룰 수 있습니다." }, { status: 403 })) as typeof fetch;
  await assert.rejects(loadSnapshots(), /관리자만/);
});
