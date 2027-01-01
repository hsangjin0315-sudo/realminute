import { test } from "node:test";
import assert from "node:assert/strict";
import {
  applyPhotoFetch,
  applyPhotoLive,
  beginPhotoFetch,
  beginPhotoMutation,
  createPhotoSync,
  isPhotoMutationCurrent,
  settlePhotoUpload,
} from "./photos.ts";

// Own broadcast lands before the upload's HTTP response (the server
// broadcasts each success first): the completion must still clear the
// progress message and report the partial failure, without overwriting
// the live list.
test("an upload completion reports its failure after its own broadcast", () => {
  const sync = createPhotoSync();
  const mseq = beginPhotoMutation(sync);
  const live = applyPhotoLive(sync, "sess-602", 2, ["a.jpg"]);
  assert.deepEqual(live, { kind: "photos", photos: ["a.jpg"] });
  const settled = settlePhotoUpload(sync, mseq, { photos: ["a.jpg"], failed: ["b.jpg: 사진 올리기 실패"] });
  assert.equal(settled.photos, null, "the live list already shown must win");
  assert.match(settled.status, /b\.jpg/, "the failed file and its reason must still be reported");
  assert.doesNotMatch(settled.status, /올리는 중/, "the progress message must be cleared");
  assert.equal(settled.reload, false, "no reload may compete with the live list");
});

// A single successful upload whose broadcast arrives first must still
// clear the progress message.
test("a successful upload clears its progress after its own broadcast", () => {
  const sync = createPhotoSync();
  const mseq = beginPhotoMutation(sync);
  applyPhotoLive(sync, "sess-602", 2, ["a.jpg"]);
  const settled = settlePhotoUpload(sync, mseq, { photos: ["a.jpg"], failed: [] });
  assert.equal(settled.photos, null);
  assert.equal(settled.status, "", "the stuck '올리는 중' progress must be cleared");
  assert.equal(settled.reload, false);
});

// The initial list read is invalidated when an upload starts; when every
// file fails there is no replacement list and no broadcast, so the
// completion must schedule an authoritative reload instead of leaving
// the grid empty.
test("an all-failed upload reloads the list its start invalidated", () => {
  const sync = createPhotoSync();
  const read = beginPhotoFetch(sync); // initial GET in flight
  const mseq = beginPhotoMutation(sync); // upload starts while the read is pending
  assert.equal(applyPhotoFetch(sync, read), false, "the older read resolves after the mutation started");
  const settled = settlePhotoUpload(sync, mseq, { photos: null, failed: ["b.jpg: 사진 올리기 실패"] });
  assert.equal(settled.photos, null, "there is no replacement list to show");
  assert.match(settled.status, /b\.jpg/, "the failure must still be reported");
  assert.equal(settled.reload, true, "an authoritative reload must recover the invalidated list");
});

// A current upload that succeeds applies its list and notifies once.
test("a current upload still applies its list", () => {
  const sync = createPhotoSync();
  const mseq = beginPhotoMutation(sync);
  const settled = settlePhotoUpload(sync, mseq, { photos: ["a.jpg"], failed: [] });
  assert.deepEqual(settled.photos, ["a.jpg"]);
  assert.equal(settled.status, "");
  assert.equal(settled.reload, false);
  assert.equal(settled.notify, true);
});

// A superseded upload reports its failure but never touches the list.
test("a superseded upload reports failure without touching the list", () => {
  const sync = createPhotoSync();
  const old = beginPhotoMutation(sync);
  const fresh = beginPhotoMutation(sync);
  assert.deepEqual(settlePhotoUpload(sync, fresh, { photos: [], failed: [] }).photos, []);
  const settled = settlePhotoUpload(sync, old, { photos: ["a.jpg"], failed: ["a.jpg: 사진 올리기 실패"] });
  assert.equal(settled.photos, null, "the older response must not restore its list");
  assert.match(settled.status, /a\.jpg/, "the older failure must still be reported");
  assert.equal(settled.reload, false, "the newer operation owns the list");
});

// A delete failure without an intervening update must reload the list
// its start invalidated; after a live update it must not.
test("a delete failure reloads only when nothing superseded it", () => {
  const sync = createPhotoSync();
  const mseq = beginPhotoMutation(sync);
  assert.equal(isPhotoMutationCurrent(sync, mseq), true, "no intervening update: reload to recover");
  applyPhotoLive(sync, "sess-602", 3, []);
  assert.equal(isPhotoMutationCurrent(sync, mseq), false, "the live update already settled the list");
});
