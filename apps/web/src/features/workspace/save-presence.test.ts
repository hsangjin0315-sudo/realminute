import assert from "node:assert/strict";
import { afterEach, it } from "node:test";
import { liveStore } from "../../lib/live.ts";
import { __editTest, editStore } from "./edit-store.ts";
const initialLive = structuredClone(liveStore.get());
afterEach(() => { __editTest.reset(); liveStore.set(structuredClone(initialLive)); });
it("a save from a same-name peer screen is announced; this screen's own save is not", () => {
  __editTest.reset();
  liveStore.set({ me: { id: "synthetic-user", name: "Demo", who: "same-user", screen: "screen-a" } });
  editStore().set({ open: true, shared: true, sid: "synthetic-session", base: 1, canonicalBase: 2, msg: "" });
  __editTest.handle({ t: "edit.saved", sid: "synthetic-session", version: 2, by: "Demo", by_screen: "screen-b" });
  assert.equal(editStore().get().base, 2);
  assert.match(editStore().get().msg, /Demo님이 판본 v2/);
  editStore().set({ canonicalBase: 3, msg: "" });
  __editTest.handle({ t: "edit.saved", sid: "synthetic-session", version: 3, by: "Demo", by_screen: "screen-a" });
  assert.equal(editStore().get().base, 3);
  assert.equal(editStore().get().msg, "");
});
