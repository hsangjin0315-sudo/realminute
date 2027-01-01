import assert from "node:assert/strict";
import test from "node:test";
import { createStore, meetingScope } from "./store.ts";

test("a meeting scope writes only while its meeting is showing", () => {
  const store = createStore<{ sid: string | null; line: string }>({ sid: "a", line: "" });
  const scope = meetingScope(store, "a");
  scope.set({ line: "from a" });
  assert.equal(store.get().line, "from a");
  assert.equal(scope.active(), true);
  store.set({ sid: "b", line: "from b" });
  scope.set({ line: "late from a" });
  assert.equal(store.get().line, "from b");
  assert.equal(scope.active(), false);
});
