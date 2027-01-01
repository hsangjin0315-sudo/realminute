import { test } from "node:test";
import assert from "node:assert/strict";
import {
  applyPhotoFetch,
  applyPhotoLive,
  beginPhotoFetch,
  createPhotoSync,
} from "./photos.ts";

// B opens a meeting (its list read is in flight) while A deletes the only
// photo: the live empty list lands first, then the older read resolves with
// the stale [a.jpg]. The stale read — success or failure — must lose.
test("a live photo update invalidates the older in-flight list read", () => {
  const sync = createPhotoSync();
  const read = beginPhotoFetch(sync); // B's GET captures [a.jpg]
  const live = applyPhotoLive(sync, "sess-598", 2, []); // A's delete lands first
  assert.deepEqual(live, { kind: "photos", photos: [] });
  assert.equal(applyPhotoFetch(sync, read), false, "the older read resolves after the live update and must be dropped");
});

test("a late list failure cannot overwrite the live recovery", () => {
  const sync = createPhotoSync();
  const read = beginPhotoFetch(sync);
  applyPhotoLive(sync, "sess-598", 2, []);
  assert.equal(applyPhotoFetch(sync, read), false, "the older failure resolves after the live recovery and must stay silent");
});

test("a read started after the live update still applies", () => {
  const sync = createPhotoSync();
  const stale = beginPhotoFetch(sync);
  applyPhotoLive(sync, "sess-598", 2, []);
  const fresh = beginPhotoFetch(sync); // reload kicked off by the update
  assert.equal(applyPhotoFetch(sync, stale), false);
  assert.equal(applyPhotoFetch(sync, fresh), true);
});

test("an obsolete live snapshot loses to the newer one already shown", () => {
  const sync = createPhotoSync();
  const first = applyPhotoLive(sync, "sess-598", 2, ["a.jpg", "b.jpg"]);
  assert.deepEqual(first, { kind: "photos", photos: ["a.jpg", "b.jpg"] });
  const late = applyPhotoLive(sync, "sess-598", 1, ["a.jpg"]);
  assert.deepEqual(late, { kind: "stale" });
});

test("a photo notice without a list falls back to reloading", () => {
  const sync = createPhotoSync();
  assert.deepEqual(applyPhotoLive(sync, "sess-598", undefined, undefined), { kind: "reload" });
});

test("photo versions are scoped to the open meeting", () => {
  const sync = createPhotoSync();
  applyPhotoLive(sync, "sess-a", 9, ["x.jpg"]);
  const other = applyPhotoLive(sync, "sess-b", 1, []);
  assert.deepEqual(other, { kind: "photos", photos: [] });
});
