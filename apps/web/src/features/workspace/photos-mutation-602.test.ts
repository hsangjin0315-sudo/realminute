import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import {
  applyPhotoFetch,
  applyPhotoLive,
  applyPhotoMessage,
  applyPhotoMutation,
  beginPhotoFetch,
  beginPhotoMutation,
  createPhotoSync,
} from "./photos.ts";

// Delay A's upload response containing a.jpg, let B delete a.jpg and finish,
// then release A's response: A must not restore the deleted thumbnail.
test("a delayed upload response loses to the delete that finished first", () => {
  const sync = createPhotoSync();
  const upload = beginPhotoMutation(sync); // A starts uploading a.jpg
  const del = beginPhotoMutation(sync); // B deletes a.jpg
  assert.equal(applyPhotoMutation(sync, del), true, "the newer delete applies");
  assert.equal(applyPhotoMutation(sync, upload), false, "the older upload resolves last and must be dropped");
});

test("a delayed upload cannot restore a photo deleted and confirmed over live", () => {
  const sync = createPhotoSync();
  const upload = beginPhotoMutation(sync); // A captures [a.jpg]
  const del = beginPhotoMutation(sync); // B deletes a.jpg
  assert.deepEqual(applyPhotoLive(sync, "sess-602", 7, []), { kind: "photos", photos: [] });
  assert.equal(applyPhotoMutation(sync, del), false, "B's own response is redundant after its broadcast");
  assert.equal(applyPhotoMutation(sync, upload), false, "A's delayed upload must not restore a.jpg");
});

test("a live photo update invalidates the pending upload", () => {
  const sync = createPhotoSync();
  const upload = beginPhotoMutation(sync);
  const live = applyPhotoLive(sync, "sess-602", 2, []); // B's delete lands first
  assert.deepEqual(live, { kind: "photos", photos: [] });
  assert.equal(applyPhotoMutation(sync, upload), false, "the upload resolves after the live delete and must be dropped");
});

test("a photo notice without a list invalidates the pending mutation", () => {
  const sync = createPhotoSync();
  const upload = beginPhotoMutation(sync);
  assert.deepEqual(applyPhotoLive(sync, "sess-602", undefined, undefined), { kind: "reload" });
  assert.equal(applyPhotoMutation(sync, upload), false, "the mutation resolves after the reload notice and must be dropped");
});

test("reconnection invalidates the pending mutation before the reload starts", () => {
  const sync = createPhotoSync();
  const upload = beginPhotoMutation(sync);
  assert.deepEqual(applyPhotoMessage(sync, "sess-602", { t: "hello" }), { kind: "reload" });
  assert.equal(applyPhotoMutation(sync, upload), false, "neither the old upload nor its failure may settle after hello");
  const retry = beginPhotoMutation(sync);
  assert.equal(applyPhotoMutation(sync, retry), true);
});

test("a mutation started after the live update still applies", () => {
  const sync = createPhotoSync();
  const stale = beginPhotoMutation(sync);
  applyPhotoLive(sync, "sess-602", 2, []);
  const fresh = beginPhotoMutation(sync); // retry kicked off after the update
  assert.equal(applyPhotoMutation(sync, stale), false);
  assert.equal(applyPhotoMutation(sync, fresh), true);
});

test("a started mutation invalidates the older in-flight list read", () => {
  const sync = createPhotoSync();
  const read = beginPhotoFetch(sync);
  beginPhotoMutation(sync);
  assert.equal(applyPhotoFetch(sync, read), false, "the older read resolves after the mutation started and must be dropped");
});

test("a read started during the mutation loses to the mutation result", () => {
  const sync = createPhotoSync();
  const op = beginPhotoMutation(sync);
  const read = beginPhotoFetch(sync); // served before the commit, resolves after
  assert.equal(applyPhotoMutation(sync, op), true);
  assert.equal(applyPhotoFetch(sync, read), false, "the pre-commit read must not overwrite the committed list");
});

test("local upload and delete responses are guarded by meeting and order", () => {
  const src = readFileSync(new URL("./photos.ts", import.meta.url), "utf8");
  const uploadAt = src.indexOf("async function upload(");
  const removeAt = src.indexOf("async function remove(");
  assert.ok(uploadAt >= 0 && removeAt >= 0, "upload and remove handlers exist");
  const end = "return { photos, status, busy, loadError, upload, remove, reload };";
  for (const [name, at] of [["upload", uploadAt], ["remove", removeAt]] as const) {
    const body = src.slice(at, src.indexOf(end, at));
    assert.match(body, /beginPhotoMutation/, `${name} must register its request order`);
    assert.match(body, /applyPhotoMutation/, `${name} must drop a superseded response`);
    assert.match(body, /opSid/, `${name} must pin the open meeting`);
    assert.match(body, /sidRef/, `${name} must ignore a response that lands after navigation`);
  }
});
