import { test, afterEach, mock } from "node:test";
import assert from "node:assert/strict";
import { alertsEnabled, notifyJobStage, setAlerts } from "./completion-alerts.ts";
const oldNotification = globalThis.Notification;
const oldStorage = globalThis.localStorage;
afterEach(() => { mock.restoreAll(); Object.defineProperty(globalThis, "Notification", { configurable: true, value: oldNotification }); Object.defineProperty(globalThis, "localStorage", { configurable: true, value: oldStorage }); });
test("notifications need explicit opt-in and permission, and a stage is sent once", async () => {
  const values = new Map<string, string>();
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: { getItem: (k: string) => values.get(k), setItem: (k: string, v: string) => values.set(k,v), removeItem: (k: string) => values.delete(k) } });
  let sent = 0, prompts = 0;
  class Alert { static permission = "granted"; static async requestPermission() { prompts++; return "granted"; } constructor() { sent++; } close() {} }
  Object.defineProperty(globalThis, "Notification", { configurable: true, value: Alert });
  notifyJobStage("demo-job", "done", () => {});
  assert.equal(sent, 0); assert.equal(prompts, 0);
  await setAlerts(true);
  assert.equal(alertsEnabled(), true); assert.equal(prompts, 1);
  notifyJobStage("demo-job", "running", () => {});
  notifyJobStage("demo-job", "awaiting_answer", () => {});
  notifyJobStage("demo-job", "awaiting_answer", () => {});
  assert.equal(sent, 1);
  await setAlerts(false);
  notifyJobStage("demo-job", "done", () => {});
  assert.equal(sent, 1);
});
