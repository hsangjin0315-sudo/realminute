import { test, mock } from "node:test";
import assert from "node:assert/strict";

Object.defineProperty(globalThis, "document", {
  configurable: true,
  value: { getElementById: () => ({ dataset: { features: "app-header accounts upload-90mb" } }), addEventListener: () => {} },
});
const { wsOp, wsStore } = await import("./workspace-store.ts");
Reflect.deleteProperty(globalThis, "document");

test("a member without wiki features is not told to publish to the wiki", async () => {
  wsStore().set({ sid: "meeting-a", currentVersion: 2 } as never);
  mock.method(globalThis, "fetch", async () => Response.json({
    phase: "ingest_none", action: "wiki_request", action_detail: "v1은 반영됐고 v2은 아직입니다. 위키에 반영을 누르세요.",
  }));
  await wsOp().refreshRecoveryStatus();
  assert.equal(wsStore().get().recoveryLine, "");
});

test("a member without wiki features still sees other recovery guidance", async () => {
  wsStore().set({ sid: "meeting-a", currentVersion: 2 } as never);
  mock.method(globalThis, "fetch", async () => Response.json({
    phase: "chunk-gap", action: "none", action_detail: "녹음 일부가 빠졌습니다.",
  }));
  await wsOp().refreshRecoveryStatus();
  assert.equal(wsStore().get().recoveryLine, "녹음 일부가 빠졌습니다.");
});
