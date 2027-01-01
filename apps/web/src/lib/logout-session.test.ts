import { test } from "node:test";
import assert from "node:assert/strict";
import { logoutHandler } from "./logout.ts";

function setup(state = { recording: false, pending: false }, emptyDevice = true) {
  const effects: string[] = [];
  const request = logoutHandler({
    safeToLeave: async () => emptyDevice,
    work: () => state,
    warn: () => effects.push("warned"),
    cover: () => effects.push("covered"),
    uncover: () => effects.push("uncovered"),
    send: () => effects.push("sent"),
  });
  const end = async () => { effects.push("ended"); };
  return { request, effects, end };
}

for (const [name, state, empty] of [
  ["recording", { recording: true, pending: false }, true],
  ["unsaved edits", { recording: false, pending: true }, true],
  ["work left on this device", { recording: false, pending: false }, false],
] as const) {
  test(`the session is not ended during ${name}`, async () => {
    const { request, effects, end } = setup({ ...state }, empty);
    await request(end);
    assert.ok(!effects.includes("ended") && !effects.includes("sent"), effects.join());
    assert.ok(effects.includes("warned"));
  });
}

test("the screen is covered while the session ends, then the page leaves", async () => {
  const { request, effects, end } = setup();
  await request(end);
  assert.deepEqual(effects, ["covered", "ended", "sent"]);
});

test("a refused password change uncovers the screen and can be tried again", async () => {
  const { request, effects, end } = setup();
  await assert.rejects(request(async () => { throw new Error("wrong password"); }), /wrong password/);
  assert.deepEqual(effects, ["covered", "uncovered"]);
  await request(end);
  assert.deepEqual(effects.slice(2), ["covered", "ended", "sent"]);
});
