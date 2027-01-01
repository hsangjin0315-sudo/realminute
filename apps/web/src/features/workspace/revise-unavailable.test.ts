import { afterEach, mock, test } from "node:test";
import assert from "node:assert/strict";
import { config } from "../../lib/config.ts";
import { wsOp, wsStore } from "./workspace-store.ts";

const initial = structuredClone(wsStore().get());
const features = config.features;
afterEach(() => { mock.restoreAll(); config.features = features; wsStore().set(structuredClone(initial)); });

for (const stage of ["review_pending", "idle", "cancelled"]) {
  test(`a server that takes no AI revision leaves no revision input (${stage})`, async () => {
    config.features = ["materials", "hwpx", "wiki"];
    const asked: string[] = [];
    mock.method(globalThis, "fetch", async (url: string) => {
      const path = new URL(String(url), "http://localhost").pathname;
      asked.push(path);
      return Response.json(path.endsWith("/session")
        ? { session: { review_stage: stage, minutes_current_version: 2 } } : { ok: true });
    });
    wsStore().set({ ...structuredClone(initial), sid: "synthetic-meeting", currentVersion: 2, chatDraft: "짧게" });
    await wsOp().refreshInputMode();
    wsOp().onChatSend();
    const s = wsStore().get();
    assert.deepEqual([s.chatDisabled, s.chatSettled, s.sendDisabled], [true, true, true]);
    assert.match(s.chatHint, /편집 버튼/);
    assert.ok(!asked.includes("/api/meetings/revise"));
  });
}
