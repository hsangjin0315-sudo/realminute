import { test } from "node:test";
import assert from "node:assert/strict";
import { logoutHandler, restoreProgress } from "./logout.ts";

test("protect work before sign-out and cover once before sending", () => {
  const effects: string[] = [];
  let recording = true, pending = false;
  const request = logoutHandler({
    work: () => ({ recording, pending }),
    warn: (text) => effects.push(text),
    cover: () => effects.push("covered"),
    send: () => effects.push("sent"),
  });
  request();
  assert.deepEqual(effects, ["녹음을 마친 뒤 로그아웃하세요."]);
  recording = false;
  pending = true;
  request();
  assert.deepEqual(effects.slice(1), ["편집과 저장을 마친 뒤 로그아웃하세요."]);
  pending = false;
  request();
  request();
  assert.deepEqual(effects.slice(2), ["covered", "sent"]);
});

test("submission failure keeps the cover and allows retry", () => {
  let attempts = 0, covered = false;
  const request = logoutHandler({
    work: () => ({ recording: false, pending: false }),
    warn: () => {},
    cover: () => { covered = true; },
    send: () => { if (++attempts === 1) throw Error(); },
  });
  request();
  assert.equal(covered, true);
  request();
  assert.equal(attempts, 2);
});

test("retry restores progress before the pending response", async () => {
  const status = { textContent: "" };
  let attempts = 0;
  const request = logoutHandler({
    work: () => ({ recording: false, pending: false }),
    warn: (text) => { status.textContent = text; },
    safeToLeave: async () => true,
    cover: () => restoreProgress(status),
    send: () => { if (++attempts === 1) throw Error(); },
  });
  await request();
  assert.match(status.textContent, /다시 시도/);
  void request();
  assert.equal(status.textContent, "로그아웃하고 있습니다.");
});

test("protect resumable work and recording begun during the storage check", async () => {
  let empty = false, recording = false, sent = 0;
  const request = logoutHandler({
    work: () => ({ recording, pending: false }),
    safeToLeave: async () => empty,
    warn: () => {}, cover: () => {}, send: () => { sent++; },
  });
  await request();
  empty = true;
  const pending = request();
  recording = true;
  await pending;
  assert.equal(sent, 0);
  recording = false;
  await request();
  assert.equal(sent, 1);
});
