import { afterEach, mock, test } from "node:test";
import assert from "node:assert/strict";
import {
  applyAttachmentFetch, applyAttachmentMessage, applyAttachmentMutation, attachmentName,
  attachmentUrl, beginAttachmentFetch, beginAttachmentMutation, createAttachmentSync,
  fetchAttachments, isAttachmentMutationCurrent, settleAttachmentUpload,
} from "./attachments.ts";
import { errMsg } from "../../lib/api.ts";

afterEach(() => { mock.restoreAll(); });

test("attachmentName shows the file name and attachmentUrl points at the download", () => {
  assert.equal(attachmentName("inputs/attachments/report.pdf"), "report.pdf");
  assert.equal(attachmentName("memo.txt"), "memo.txt");
  const url = attachmentUrl("s1", "inputs/attachments/report.pdf");
  assert.match(url, /^\/api\/meetings\/attachment\?/);
  assert.match(url, /session_id=s1/);
  assert.match(url, /attachment_id=inputs/);
});

test("fetchAttachments returns the server list and throws its reason on failure", async () => {
  mock.method(globalThis, "fetch", async () => Response.json({ ok: true, attachments: ["inputs/attachments/a.txt"] }));
  assert.deepEqual(await fetchAttachments("s1"), ["inputs/attachments/a.txt"]);
  mock.restoreAll();
  mock.method(globalThis, "fetch", async () => Response.json({ ok: true }));
  assert.deepEqual(await fetchAttachments("s1"), []);
  mock.restoreAll();
  mock.method(globalThis, "fetch", async () => new Response(
    JSON.stringify({ ok: false, error: "attachment index locked" }), { status: 500 }));
  await assert.rejects(fetchAttachments("s1"), /attachment index locked/);
  try {
    await fetchAttachments("s1");
    assert.fail("must throw while the attachment index is locked");
  } catch (err) {
    assert.ok(errMsg(err).length > 0, "thrown failure must map to a message the dialog can show");
  }
});

test("a stale read never overwrites a newer mutation", () => {
  const sync = createAttachmentSync();
  const read = beginAttachmentFetch(sync);
  const mut = beginAttachmentMutation(sync);
  assert.equal(applyAttachmentFetch(sync, read), false);
  assert.equal(isAttachmentMutationCurrent(sync, mut), true);
});

test("only the newest mutation settles, and an empty answer triggers a reread", () => {
  const sync = createAttachmentSync();
  const first = beginAttachmentMutation(sync);
  const second = beginAttachmentMutation(sync);
  const stale = settleAttachmentUpload(sync, first, { attachments: ["inputs/attachments/a.txt"], failed: [] });
  assert.equal(stale.attachments, null);
  assert.equal(stale.reload, false);
  const fresh = settleAttachmentUpload(sync, second, { attachments: ["inputs/attachments/a.txt"], failed: ["b.txt: boom"] });
  assert.deepEqual(fresh.attachments, ["inputs/attachments/a.txt"]);
  assert.match(fresh.status, /boom/);
  assert.equal(fresh.notify, true);
  const third = beginAttachmentMutation(sync);
  const empty = settleAttachmentUpload(sync, third, { attachments: null, failed: [] });
  assert.equal(empty.reload, true);
});

test("live attachments replace the list, other sessions and old versions are stale", () => {
  const sync = createAttachmentSync();
  const first = applyAttachmentMessage(sync, "s1", { t: "attachments", session_id: "s1", attachments: ["inputs/attachments/a.txt"], v: 2 });
  assert.equal(first.kind, "attachments");
  const older = applyAttachmentMessage(sync, "s1", { t: "attachments", session_id: "s1", attachments: [], v: 1 });
  assert.equal(older.kind, "stale");
  const other = applyAttachmentMessage(sync, "s1", { t: "attachments", session_id: "s2", attachments: [], v: 9 });
  assert.equal(other.kind, "stale");
  const hello = applyAttachmentMessage(sync, "s1", { t: "hello" });
  assert.equal(hello.kind, "reload");
  assert.equal(applyAttachmentMutation(sync, beginAttachmentMutation(sync)), true);
});
