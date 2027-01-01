import { afterEach, test, mock } from "node:test";
import assert from "node:assert/strict";
import { loadVersionOptions } from "./workspace-store.ts";

afterEach(() => mock.restoreAll());

test("the version list says whether this account may confirm", async () => {
  for (const [sent, expected] of [[{ can_confirm: false }, false], [{ can_confirm: true }, true], [{}, true]] as const) {
    mock.method(globalThis, "fetch", async () => Response.json({ ok: true, index: { current_version: 1, versions: [] }, ...sent }));
    assert.equal((await loadVersionOptions("meeting-a")).mayConfirm, expected, JSON.stringify(sent));
    mock.restoreAll();
  }
});
