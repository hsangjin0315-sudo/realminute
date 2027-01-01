import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { liveStore, startLive } from "../../lib/live.ts";
import { __editTest, editOp, editStore } from "./edit-store.ts";
import { wsStore } from "./workspace-store.ts";

const globals = globalThis as unknown as Record<string, unknown>;
const REFUSAL = "Demo: no permission to edit this meeting";

describe("a refused shared-edit join does not leave the editor waiting", () => {
  beforeEach(() => {
    globals.window = { setTimeout: () => 1, clearTimeout: () => {}, addEventListener: () => {}, requestAnimationFrame: () => 1 };
    globals.document = { getElementById: () => null, addEventListener: () => {} };
    globals.localStorage = { length: 0, key: () => null, getItem: () => null, setItem: () => {}, removeItem: () => {} };
    globals.WebSocket = class { static OPEN = 1; static CONNECTING = 0; readyState = 1; send() {} };
    globals.location = { protocol: "http:", host: "localhost" };
    mock.method(globalThis, "fetch", async () => Response.json({ ok: true, html: "", errors: [] }));
    startLive();
    __editTest.reset();
    liveStore.set({ link: "up" });
    wsStore().set({ sid: "demo-viewer", currentVersion: 1, currentMinutesRaw: "Demo minutes" });
  });
  afterEach(() => {
    mock.restoreAll();
    __editTest.reset();
  });

  it("closes the editor and says why", async () => {
    await editOp().start();
    assert.equal(editStore().get().busy, true);
    __editTest.handle({ t: "error", sid: "demo-viewer", doc: "minutes", error: REFUSAL });
    const st = editStore().get();
    assert.equal(st.open, false);
    assert.equal(st.busy, false);
    assert.equal(st.noteFor, "demo-viewer");
    assert.deepEqual(st.note, [REFUSAL]);
  });
});
