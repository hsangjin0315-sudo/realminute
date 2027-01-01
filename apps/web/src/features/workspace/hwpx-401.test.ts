import { afterEach, test, mock } from "node:test";
import assert from "node:assert/strict";
import { wsOp, wsStore } from "./workspace-store.ts";
const initial = structuredClone(wsStore().get());
afterEach(() => { mock.restoreAll(); wsStore().set(structuredClone(initial)); });

function failHwpx() {
  mock.method(globalThis, "fetch", async () =>
    Response.json({ ok: false, error: "synthetic renderer outage" }, { status: 500 }));
}

test("failed HWPX status after a variant switch clears the previous result-kind download", async () => {
  wsStore().set({ sid: "demo-hwpx", currentVersion: 3, hwpxTemplate: "meeting_public_kr_v3", hwpxVariant: "external",
    hwpxHref: "/api/meetings/hwpx/download?session_id=demo-hwpx&version=3&template=meeting_public_kr_v3",
    hwpxStatus: "HWPX 준비됨. 내려받기로 저장하세요.", hwpxStatusError: false });
  failHwpx();
  await wsOp().refreshHwpxStatus();
  const s = wsStore().get();
  assert.equal(s.hwpxHref, null);
  assert.match(s.hwpxStatus, /synthetic renderer outage/);
  assert.equal(s.hwpxStatusError, true);
});

test("failed HWPX status after a template switch clears the previous template download", async () => {
  wsStore().set({ sid: "demo-hwpx", currentVersion: 3, hwpxTemplate: "internal_report_kr_v1", hwpxVariant: "main",
    hwpxHref: "/api/meetings/hwpx/download?session_id=demo-hwpx&version=3&template=meeting_public_kr_v3",
    hwpxStatus: "HWPX 준비됨. 내려받기로 저장하세요.", hwpxStatusError: false });
  failHwpx();
  await wsOp().refreshHwpxStatus();
  const s = wsStore().get();
  assert.equal(s.hwpxHref, null);
  assert.match(s.hwpxStatus, /synthetic renderer outage/);
  assert.equal(s.hwpxStatusError, true);
});

test("failed HWPX status after loading a newer version clears the previous version download", async () => {
  wsStore().set({ sid: "demo-hwpx", currentVersion: 4, hwpxTemplate: "meeting_public_kr_v3", hwpxVariant: "main",
    hwpxHref: "/api/meetings/hwpx/download?session_id=demo-hwpx&version=3&template=meeting_public_kr_v3",
    hwpxStatus: "HWPX 준비됨. 내려받기로 저장하세요.", hwpxStatusError: false });
  failHwpx();
  await wsOp().refreshHwpxStatus();
  const s = wsStore().get();
  assert.equal(s.hwpxHref, null);
  assert.match(s.hwpxStatus, /synthetic renderer outage/);
  assert.equal(s.hwpxStatusError, true);
});

test("switching the HWPX result kind drops the old download even before the failed refresh lands", async () => {
  wsStore().set({ sid: "demo-hwpx", currentVersion: 3, hwpxTemplate: "meeting_public_kr_v3", hwpxVariant: "main",
    hwpxHref: "/api/meetings/hwpx/download?session_id=demo-hwpx&version=3&template=meeting_public_kr_v3",
    hwpxStatus: "HWPX 준비됨. 내려받기로 저장하세요.", hwpxStatusError: false });
  failHwpx();
  wsOp().onHwpxVariantChange("external");
  assert.equal(wsStore().get().hwpxVariant, "external");
  assert.equal(wsStore().get().hwpxHref, null);
  await wsOp().refreshHwpxStatus();
  await new Promise((r) => setTimeout(r, 0));
  const s = wsStore().get();
  assert.equal(s.hwpxHref, null);
  assert.match(s.hwpxStatus, /synthetic renderer outage/);
  assert.equal(s.hwpxStatusError, true);
});
