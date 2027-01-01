import assert from "node:assert/strict";
import { describe, it } from "node:test";

describe("opening the app", () => {
  it("connects the iPhone account so uploads left from the last run continue", async () => {
    const target = new EventTarget();
    const posted: string[] = [];
    (globalThis as Record<string, unknown>).window = {
      location: { origin: "https://app.example" },
      setInterval: () => 0,
      clearInterval: () => {},
      setTimeout: globalThis.setTimeout.bind(globalThis),
      addEventListener: target.addEventListener.bind(target),
      removeEventListener: target.removeEventListener.bind(target),
      dispatchEvent: target.dispatchEvent.bind(target),
      webkit: {
        messageHandlers: {
          realminuteNative: {
            postMessage(body: { id: string; action: string }) {
              posted.push(body.action);
              const payload = body.action === "getCapabilities"
                ? { ok: true, features: ["serverSegmentUpload"], serverOrigin: "https://app.example" }
                : { ok: true, scoped: true };
              queueMicrotask(() => target.dispatchEvent(
                new CustomEvent("realminute-native-reply", { detail: { id: body.id, payload } }),
              ));
            },
          },
        },
      },
    };
    (globalThis as Record<string, unknown>).document = {
      hidden: false,
      getElementById: () => null,
      addEventListener: () => {},
    };
    globalThis.fetch = async () => new Response("{}", { status: 404 });

    const { initApp } = await import("./init.ts");
    initApp();
    await new Promise((resolve) => globalThis.setTimeout(resolve, 20));

    assert.ok(posted.includes("syncAccount"), posted.join(","));
  });
});
