import assert from "node:assert/strict";
import { afterEach, describe, it } from "node:test";
import { resetNativeBridgeForTest } from "./lib/native-bridge.ts";
import { syncNativeAccountOnVisible } from "./init.ts";

function installApp(origin: string, responder: (body: Record<string, unknown>) => Record<string, unknown> | null) {
  const target = new EventTarget();
  const posted: Array<Record<string, unknown>> = [];
  (globalThis as Record<string, unknown>).window = {
    location: { origin },
    addEventListener: target.addEventListener.bind(target),
    removeEventListener: target.removeEventListener.bind(target),
    dispatchEvent: target.dispatchEvent.bind(target),
    webkit: {
      messageHandlers: {
        realminuteNative: {
          postMessage(body: Record<string, unknown>) {
            posted.push(body);
            const payload = responder(body);
            if (payload) {
              queueMicrotask(() => {
                target.dispatchEvent(new CustomEvent("realminute-native-reply", { detail: { id: body.id, payload } }));
              });
            }
          },
        },
      },
    },
  };
  return posted;
}

afterEach(() => {
  resetNativeBridgeForTest();
  delete (globalThis as Record<string, unknown>).window;
});

describe("init syncNativeAccountOnVisible", () => {
  it("skips syncAccount when app lacks serverSegmentUpload", async () => {
    const posted = installApp("https://app.example", (body) => {
      if (body.action === "getCapabilities") {
        return {
          ok: true,
          platform: "ios",
          features: ["recording"],
          serverOrigin: "https://app.example",
        };
      }
      return { ok: true };
    });
    assert.equal(await syncNativeAccountOnVisible(), false);
    assert.deepEqual(posted.map((p) => p.action), ["getCapabilities"]);
  });

  it("calls syncAccount when origin matches and serverSegmentUpload is advertised", async () => {
    const posted = installApp("https://app.example", (body) => {
      if (body.action === "getCapabilities") {
        return {
          ok: true,
          platform: "ios",
          features: ["recording", "serverSegmentUpload"],
          serverOrigin: "https://app.example",
        };
      }
      return { ok: true, scoped: true };
    });
    assert.equal(await syncNativeAccountOnVisible(), true);
    assert.deepEqual(posted.map((p) => p.action), ["getCapabilities", "syncAccount"]);
  });
});
