import { test, afterEach, mock } from "node:test";
import assert from "node:assert/strict";
import { clearStallAlert, notifyStall, setAlerts } from "./completion-alerts.ts";
const oldNotification = globalThis.Notification;
const oldStorage = globalThis.localStorage;
afterEach(() => { mock.restoreAll(); Object.defineProperty(globalThis, "Notification", { configurable: true, value: oldNotification }); Object.defineProperty(globalThis, "localStorage", { configurable: true, value: oldStorage }); });
function install() {
  const values = new Map<string, string>();
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: { getItem: (k: string) => values.get(k), setItem: (k: string, v: string) => values.set(k, v), removeItem: (k: string) => values.delete(k) } });
  const instances: Array<{ onclick: (() => void) | null; closed: boolean }> = [];
  class Alert {
    static permission = "granted";
    static async requestPermission() { return "granted"; }
    onclick: (() => void) | null = null;
    closed = false;
    constructor() { instances.push(this); }
    close() { this.closed = true; }
  }
  Object.defineProperty(globalThis, "Notification", { configurable: true, value: Alert });
  return instances;
}
test("a stalled recording notifies once per stall episode, after recovery again", async () => {
  const instances = install();
  let opened = 0;
  const open = () => { opened++; };
  notifyStall("stall-episode", open);
  assert.equal(instances.length, 0);
  await setAlerts(true);
  notifyStall("stall-episode", open);
  notifyStall("stall-episode", open);
  assert.equal(instances.length, 1);
  notifyStall("stall-other", open);
  assert.equal(instances.length, 2);
  instances[0].onclick?.();
  assert.equal(opened, 1);
  assert.equal(instances[0].closed, true);
  clearStallAlert("stall-episode");
  notifyStall("stall-episode", open);
  assert.equal(instances.length, 3);
});
test("clearing a stall alert never notifies and never throws without permission", async () => {
  install();
  clearStallAlert("stall-missing");
  await setAlerts(false);
  notifyStall("stall-missing", () => {});
});
