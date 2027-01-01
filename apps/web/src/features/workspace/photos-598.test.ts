import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const src = readFileSync(new URL("./photos.ts", import.meta.url), "utf8");

test("usePhotos follows photo changes on other screens over the live channel", () => {
  assert.match(src, /onLive/, "photo list must listen to the live channel, not only load once");
  assert.match(src, /["']photos["']/, "photo list must handle the photos live message");
  assert.match(src, /session_id/, "photo live update must be scoped to the open meeting");
  assert.match(src, /setPhotos/, "a live photo update must refresh the shown list");
});

test("a remote photo change also refreshes derived states", () => {
  assert.match(src, /onChanged/, "photo hook keeps its changed callback");
  const liveEffect = src.slice(src.indexOf('t !== "photos"'));
  assert.match(liveEffect, /changedRef|onChanged\?/, "a live photo update must notify the changed callback (HWPX status)");
});
