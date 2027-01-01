import { test } from "node:test";
import assert from "node:assert/strict";
import { askConfirm, confirmPending, confirmStore } from "./confirm.ts";

const tick = () => new Promise((resolve) => setTimeout(resolve, 0));

test("a second question waits for the first answer instead of being declined", async () => {
  const first = askConfirm({ title: "First?", description: "Example first", confirmLabel: "Yes" });
  const second = askConfirm({ title: "Second?", description: "Example second", confirmLabel: "Yes" });
  await tick();
  assert.equal(confirmStore.get().ask?.title, "First?");
  confirmStore.get().ask?.resolve(false);
  assert.equal(await first, false);
  await tick();
  assert.equal(confirmStore.get().ask?.title, "Second?");
  confirmStore.get().ask?.resolve(true);
  assert.equal(await second, true);
  assert.equal(confirmStore.get().ask, null);
});

test("the input that answered a question still counts as pending until it finishes", async () => {
  const answer = askConfirm({ title: "Close?", description: "Example close", confirmLabel: "Close" });
  await tick();
  assert.equal(confirmPending(), true);
  confirmStore.get().ask?.resolve(false);
  assert.equal(confirmPending(), true);
  await answer;
  await tick();
  assert.equal(confirmPending(), false);
});
