import { afterEach, test, mock } from "node:test";
import assert from "node:assert/strict";
import { wsOp, wsStore } from "./workspace-store.ts";

const initial = structuredClone(wsStore().get());
afterEach(() => { mock.restoreAll(); wsStore().set(structuredClone(initial)); });

test("a failed conversation-status check shows the server cause with retry guidance (#591)", async () => {
  wsStore().set({ ...structuredClone(initial), sid: "meet-input-1", visible: true, chatHint: "", inputModeError: false });
  mock.method(globalThis, "fetch", async (url: string) => {
    const u = String(url);
    if (u.includes("/api/meetings/session")) return Response.json({ ok: false, error: "DB 읽기 실패" }, { status: 500 });
    if (u.includes("/api/meetings/chat")) return Response.json({ ok: true, messages: [] });
    if (u.includes("/api/meetings/pending")) return Response.json({ ok: true });
    return Response.json({ ok: true });
  });
  await wsOp().refreshInputMode();
  const s = wsStore().get();
  assert.equal(s.inputModeError, true);
  assert.match(s.chatHint, /DB 읽기 실패/);
  assert.match(s.chatHint, /다시/);
});

test("the conversation status recovers on retry after showing the cause (#591)", async () => {
  wsStore().set({ ...structuredClone(initial), sid: "meet-input-1", visible: true, chatHint: "", inputModeError: false });
  mock.method(globalThis, "fetch", async (url: string) => {
    const u = String(url);
    if (u.includes("/api/meetings/session")) return Response.json({ ok: false, error: "DB 읽기 실패" }, { status: 500 });
    return Response.json({ ok: true });
  });
  await wsOp().refreshInputMode();
  assert.equal(wsStore().get().inputModeError, true);
  assert.match(wsStore().get().chatHint, /DB 읽기 실패/);
  mock.restoreAll();
  mock.method(globalThis, "fetch", async (url: string) => {
    const u = String(url);
    if (u.includes("/api/meetings/session")) {
      return Response.json({ ok: true, session: { review_stage: "idle" } });
    }
    return Response.json({ ok: true });
  });
  await wsOp().refreshInputMode();
  const back = wsStore().get();
  assert.equal(back.inputModeError, false);
  assert.doesNotMatch(back.chatHint, /DB 읽기 실패/);
});
