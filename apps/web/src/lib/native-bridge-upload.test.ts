import assert from "node:assert/strict";
import { afterEach, describe, it } from "node:test";
import { getNativeBridge, resetNativeBridgeForTest } from "./native-bridge.ts";

interface FakeEnv {
  target: EventTarget;
  posted: Array<Record<string, unknown>>;
  reply: (detail: Record<string, unknown>) => void;
}

function installFakeWebKit(origin: string): FakeEnv {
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
          },
        },
      },
    },
  };
  return {
    target,
    posted,
    reply(detail) {
      target.dispatchEvent(new CustomEvent("realminute-native-reply", { detail }));
    },
  };
}

afterEach(() => {
  resetNativeBridgeForTest();
  delete (globalThis as Record<string, unknown>).window;
});

describe("native-bridge account-scoped upload queue", () => {
  it("lists local recordings and parses only well-formed rows", async () => {
    const env = installFakeWebKit("https://example.com");
    const bridge = getNativeBridge()!;
    const rows = bridge.listRecordings();
    const request = env.posted.at(-1);
    assert.equal(request?.action, "listRecordings");
    env.reply({
      id: request?.id,
      payload: {
        ok: true,
        rows: [
          { key: "a".repeat(32), date: "2026-12-30", bytes: 64000, status: "sent", sent: true, partial: false, sessionId: "회의.1" },
          { key: "wrong", date: "2026-12-30", bytes: 10, status: "ready" },
        ],
      },
    });
    assert.deepEqual(await rows, [
      { key: "a".repeat(32), date: "2026-12-30", bytes: 64000, status: "sent", sent: true, partial: false, sessionId: "회의.1" },
    ]);
  });

  it("retries and deletes only the named recording", async () => {
    const env = installFakeWebKit("https://example.com");
    const bridge = getNativeBridge()!;
    const key = "b".repeat(32);
    const retry = bridge.retryUpload(key);
    env.reply({ id: env.posted.at(-1)?.id, payload: { ok: true } });
    assert.deepEqual(await retry, { ok: true, error: undefined });
    assert.equal(env.posted.at(-1)?.action, "retryUpload");
    assert.equal(env.posted.at(-1)?.key, key);

    const remove = bridge.deleteRecording(key);
    env.reply({ id: env.posted.at(-1)?.id, payload: { ok: false, error: "account_scope_required" } });
    assert.deepEqual(await remove, { ok: false, error: "account_scope_required" });
    assert.equal(env.posted.at(-1)?.action, "deleteRecording");
  });
});
