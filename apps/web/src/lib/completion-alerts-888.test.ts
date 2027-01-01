import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { alertsEnabled, alertsMessageStale, completionCoverageLine, setAlerts } from "./completion-alerts.ts";

const oldNotification = globalThis.Notification;
const oldStorage = globalThis.localStorage;

function mockEnv(permission: string) {
  const values = new Map<string, string>();
  Object.defineProperty(globalThis, "localStorage", {
    configurable: true,
    value: {
      getItem: (k: string) => values.get(k) ?? null,
      setItem: (k: string, v: string) => { values.set(k, v); },
      removeItem: (k: string) => { values.delete(k); },
    },
  });
  class Alert {
    static permission = permission;
    static async requestPermission() { return permission; }
  }
  Object.defineProperty(globalThis, "Notification", { configurable: true, value: Alert });
  return values;
}

function restoreEnv() {
  Object.defineProperty(globalThis, "Notification", { configurable: true, value: oldNotification });
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: oldStorage });
}

describe("completion alerts say their coverage up front", () => {
  it("the always-visible line names what the alerts cover", () => {
    const line = completionCoverageLine();
    assert.match(line, /완료/);
    assert.match(line, /확인 질문/);
    assert.match(line, /실패/);
  });

  it("a denial names the coverage instead of only pointing at settings", async () => {
    try {
      mockEnv("denied");
      const denial = await setAlerts(true);
      assert.match(denial, /브라우저 설정/);
      assert.match(denial, /완료/);
      assert.equal(alertsEnabled(), false);
    } finally {
      restoreEnv();
    }
  });

  it("a stale denial clears once allowed, other messages stay", () => {
    const denial = "브라우저 설정에서 알림을 허용한 뒤 다시 켜 주세요.";
    try {
      mockEnv("denied");
      assert.equal(alertsMessageStale(denial), false);
      assert.equal(alertsMessageStale("작업 알림을 껐습니다."), false);
      assert.equal(alertsMessageStale(""), false);
    } finally {
      restoreEnv();
    }
    try {
      mockEnv("granted");
      assert.equal(alertsMessageStale(denial), true);
      assert.equal(alertsMessageStale("작업 알림을 껐습니다."), false);
    } finally {
      restoreEnv();
    }
  });
});
