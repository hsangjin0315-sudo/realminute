import { afterEach, mock, test } from "node:test";
import assert from "node:assert/strict";
import {
  applyPhotoFetch,
  applyPhotoMessage,
  beginPhotoFetch,
  createPhotoSync,
  fetchPhotos,
} from "./photos.ts";

afterEach(() => { mock.restoreAll(); });

const sid = "demo-photo-restart";
const hello = { t: "hello", sessions: [] };
const snapshot = (v: number, photos: string[]) => ({ t: "photos", session_id: sid, v, photos });

for (const [action, photos] of [
  ["addition", ["before.jpg", "added.jpg"]],
  ["removal", []],
] as const) {
  test(`a restarted server's first photo ${action} applies after a high previous version`, () => {
    const sync = createPhotoSync();
    assert.deepEqual(applyPhotoMessage(sync, sid, snapshot(10, ["before.jpg"])), {
      kind: "photos", photos: ["before.jpg"],
    });
    assert.deepEqual(applyPhotoMessage(sync, sid, { t: "closed" }), { kind: "stale" });
    assert.deepEqual(applyPhotoMessage(sync, sid, hello), { kind: "reload" });
    assert.deepEqual(applyPhotoMessage(sync, sid, snapshot(1, [...photos])), {
      kind: "photos", photos: [...photos],
    });
    assert.deepEqual(applyPhotoMessage(sync, sid, snapshot(1, ["duplicate.jpg"])), { kind: "stale" });
    assert.deepEqual(applyPhotoMessage(sync, sid, snapshot(2, ["newest.jpg"])), {
      kind: "photos", photos: ["newest.jpg"],
    });
    assert.deepEqual(applyPhotoMessage(sync, sid, snapshot(1, ["late.jpg"])), { kind: "stale" });
  });
}

test("reconnection invalidates a pre-restart read before the reload starts", () => {
  const sync = createPhotoSync();
  applyPhotoMessage(sync, sid, snapshot(10, ["before.jpg"]));
  const old = beginPhotoFetch(sync);
  assert.deepEqual(applyPhotoMessage(sync, sid, hello), { kind: "reload" });
  assert.equal(applyPhotoFetch(sync, old), false, "neither old success nor old failure may settle after hello");
  const reload = beginPhotoFetch(sync);
  assert.equal(applyPhotoFetch(sync, reload), true);
  applyPhotoMessage(sync, sid, snapshot(1, []));
  assert.equal(applyPhotoFetch(sync, reload), false, "the first post-restart change also supersedes the reload");
});

test("reconnection reloads changes missed while disconnected even without another photo event", async () => {
  const sync = createPhotoSync();
  applyPhotoMessage(sync, sid, snapshot(10, ["removed.jpg"]));
  applyPhotoMessage(sync, sid, { t: "closed" });
  assert.deepEqual(applyPhotoMessage(sync, sid, hello), { kind: "reload" });
  const requested: string[] = [];
  mock.method(globalThis, "fetch", async (url: string) => {
    requested.push(String(url));
    return Response.json({ ok: true, photos: ["missed.jpg"] });
  });
  const read = beginPhotoFetch(sync);
  const photos = await fetchPhotos(sid);
  assert.equal(applyPhotoFetch(sync, read), true);
  assert.deepEqual(photos, ["missed.jpg"]);
  assert.deepEqual(requested, [`/api/meetings/photos?session_id=${sid}`]);
  assert.deepEqual(applyPhotoMessage(sync, sid, snapshot(1, [])), { kind: "photos", photos: [] });
});

test("a restarted server snapshot supersedes a delayed failing reconnect reload", async () => {
  const sync = createPhotoSync();
  applyPhotoMessage(sync, sid, snapshot(10, ["before.jpg"]));
  applyPhotoMessage(sync, sid, hello);
  let finish!: (response: Response) => void;
  mock.method(globalThis, "fetch", () => new Promise<Response>((resolve) => { finish = resolve; }));
  const read = beginPhotoFetch(sync);
  const pending = fetchPhotos(sid);
  assert.deepEqual(applyPhotoMessage(sync, sid, snapshot(1, [])), { kind: "photos", photos: [] });
  finish(Response.json({ ok: false, error: "synthetic old read failure" }, { status: 500 }));
  await assert.rejects(pending, /synthetic old read failure/);
  assert.equal(applyPhotoFetch(sync, read), false, "the failure cannot hide the recovered live photos");
});

test("reconnection keeps unrelated photo notices from setting the open meeting's version", () => {
  const sync = createPhotoSync();
  applyPhotoMessage(sync, sid, snapshot(10, ["before.jpg"]));
  applyPhotoMessage(sync, sid, hello);
  const read = beginPhotoFetch(sync);
  assert.deepEqual(applyPhotoMessage(sync, sid, { ...snapshot(100, ["other.jpg"]), session_id: "demo-other" }), {
    kind: "stale",
  });
  assert.equal(applyPhotoFetch(sync, read), true);
  assert.deepEqual(applyPhotoMessage(sync, sid, snapshot(1, [])), { kind: "photos", photos: [] });
});
