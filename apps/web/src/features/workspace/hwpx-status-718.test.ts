import { afterEach, test, mock } from "node:test";
import assert from "node:assert/strict";
import { wsOp, wsStore } from "./workspace-store.ts";
const initial = structuredClone(wsStore().get());
afterEach(() => { mock.restoreAll(); wsStore().set(structuredClone(initial)); });

function statusWith(renders: unknown[]) {
  mock.method(globalThis, "fetch", async () => Response.json({ ok: true, renders }));
}

test("a failed HWPX render without a file still shows its cause after reload", async () => {
  wsStore().set({ sid: "demo-hwpx", currentVersion: 3, hwpxTemplate: "meeting_public_kr_v3", hwpxVariant: "main",
    hwpxHref: null, hwpxStatus: "", hwpxStatusError: false });
  statusWith([{ template: "meeting_public_kr_v3", variant: "main", exists: false, verified: false,
    plan_status: "blocked", error: "HWPX 렌더 계획을 세우지 못했습니다.", log: "line one\nR-001 template blocked" }]);
  await wsOp().refreshHwpxStatus();
  const s = wsStore().get();
  assert.equal(s.hwpxHref, null);
  assert.equal(s.hwpxStatusError, false);
  assert.match(s.hwpxStatus, /HWPX 만들기 실패/);
  assert.match(s.hwpxStatus, /렌더 계획/);
  assert.match(s.hwpxStatus, /R-001 template blocked/);
  assert.match(s.hwpxStatus, /다시 만들기를 누르세요/);
});

test("an unverified HWPX file shows the server reason instead of the generic line", async () => {
  wsStore().set({ sid: "demo-hwpx", currentVersion: 3, hwpxTemplate: "meeting_public_kr_v3", hwpxVariant: "main",
    hwpxHref: null, hwpxStatus: "", hwpxStatusError: false });
  statusWith([{ template: "meeting_public_kr_v3", variant: "main", exists: true, verified: false,
    plan_status: "failed", error: "HWPX 검증에 실패했습니다.", log: "verify failed: bad zip" }]);
  await wsOp().refreshHwpxStatus();
  const s = wsStore().get();
  assert.equal(s.hwpxHref, null);
  assert.match(s.hwpxStatus, /HWPX 만들기 실패/);
  assert.match(s.hwpxStatus, /검증에 실패/);
  assert.match(s.hwpxStatus, /bad zip/);
  assert.match(s.hwpxStatus, /다시 만들기를 누르세요/);
});

test("a template with no render attempt stays silent", async () => {
  wsStore().set({ sid: "demo-hwpx", currentVersion: 3, hwpxTemplate: "meeting_public_kr_v3", hwpxVariant: "main",
    hwpxHref: null, hwpxStatus: "", hwpxStatusError: false });
  statusWith([{ template: "meeting_public_kr_v3", variant: "main", exists: false, verified: false,
    plan_status: null, error: null, log: "" }]);
  await wsOp().refreshHwpxStatus();
  const s = wsStore().get();
  assert.equal(s.hwpxStatus, "");
  assert.equal(s.hwpxStatusError, false);
});
