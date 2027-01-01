import { afterEach, test, mock } from "node:test";
import assert from "node:assert/strict";
import { wsOp, wsStore } from "./workspace-store.ts";
const initial = structuredClone(wsStore().get());
afterEach(() => { mock.restoreAll(); wsStore().set(structuredClone(initial)); });

test("a stale prepared HWPX read cannot restore a download the newer read cleared (#603)", async () => {
  wsStore().set({ sid: "demo-hwpx", currentVersion: 3, hwpxTemplate: "meeting_public_kr_v3", hwpxVariant: "main",
    hwpxHref: null, hwpxStatus: "", hwpxStatusError: false });
  let releaseOld!: () => void;
  let calls = 0;
  mock.method(globalThis, "fetch", async () => {
    if (++calls === 1) {
      return new Promise<Response>((resolve) => {
        releaseOld = () => resolve(Response.json({ ok: true,
          renders: [{ template: "meeting_public_kr_v3", variant: "main", exists: true, verified: true }] }));
      });
    }
    return Response.json({ ok: true, renders: [] });
  });
  const old = wsOp().refreshHwpxStatus();
  await wsOp().refreshHwpxStatus();
  assert.equal(wsStore().get().hwpxHref, null);
  assert.equal(wsStore().get().hwpxStatus, "");
  releaseOld(); await old;
  const s = wsStore().get();
  assert.equal(s.hwpxHref, null);
  assert.equal(s.hwpxStatus, "");
  assert.equal(s.hwpxStatusError, false);
});

test("a stale empty HWPX read cannot clear a download the newer read found (#603)", async () => {
  wsStore().set({ sid: "demo-hwpx", currentVersion: 3, hwpxTemplate: "meeting_public_kr_v3", hwpxVariant: "main",
    hwpxHref: null, hwpxStatus: "", hwpxStatusError: false });
  let releaseOld!: () => void;
  let calls = 0;
  mock.method(globalThis, "fetch", async () => {
    if (++calls === 1) {
      return new Promise<Response>((resolve) => {
        releaseOld = () => resolve(Response.json({ ok: true, renders: [] }));
      });
    }
    return Response.json({ ok: true,
      renders: [{ template: "meeting_public_kr_v3", variant: "main", exists: true, verified: true }] });
  });
  const old = wsOp().refreshHwpxStatus();
  await wsOp().refreshHwpxStatus();
  const fresh = wsStore().get();
  assert.ok(fresh.hwpxHref);
  assert.match(fresh.hwpxStatus, /준비됨/);
  releaseOld(); await old;
  const s = wsStore().get();
  assert.ok(s.hwpxHref);
  assert.match(s.hwpxStatus, /준비됨/);
  assert.equal(s.hwpxStatusError, false);
});
