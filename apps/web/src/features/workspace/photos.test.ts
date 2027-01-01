import { afterEach, mock, test } from "node:test";
import assert from "node:assert/strict";
import { addTaken, fetchPhotos, takenCount } from "./photos.ts";
import { errMsg } from "../../lib/api.ts";

afterEach(() => { mock.restoreAll(); });

test("photo counts stay per meeting for the page's lifetime", () => {
  assert.equal(takenCount("demo-a"), 0);
  assert.equal(addTaken("demo-a", 1), 1);
  assert.equal(addTaken("demo-a", 2), 3);
  assert.equal(takenCount("demo-b"), 0);
  assert.equal(addTaken("demo-b", -1), 0);
  assert.equal(takenCount("demo-a"), 3);
});

test("fetchPhotos returns the server list and throws its reason on failure", async () => {
  mock.method(globalThis, "fetch", async () => Response.json({ ok: true, photos: ["a.jpg", "b.jpg"] }));
  assert.deepEqual(await fetchPhotos("s1"), ["a.jpg", "b.jpg"]);
  mock.restoreAll();
  mock.method(globalThis, "fetch", async () => Response.json({ ok: true }));
  assert.deepEqual(await fetchPhotos("s1"), []);
  mock.restoreAll();
  mock.method(globalThis, "fetch", async () => new Response(
    JSON.stringify({ ok: false, error: "photo index locked" }), { status: 500 }));
  await assert.rejects(fetchPhotos("s1"), /photo index locked/);
  try {
    await fetchPhotos("s1");
    assert.fail("must throw while the photo index is locked");
  } catch (err) {
    assert.ok(errMsg(err).length > 0, "thrown failure must map to a message the dialog can show");
  }
});

test("fetchPhotos recovers on retry after the index unlocks", async () => {
  let calls = 0;
  mock.method(globalThis, "fetch", async () => {
    calls += 1;
    if (calls === 1) return new Response(JSON.stringify({ ok: false, error: "photo index locked" }), { status: 500 });
    return Response.json({ ok: true, photos: ["a.jpg"] });
  });
  await assert.rejects(fetchPhotos("s1"), /photo index locked/);
  assert.deepEqual(await fetchPhotos("s1"), ["a.jpg"]);
  assert.equal(calls, 2);
});
