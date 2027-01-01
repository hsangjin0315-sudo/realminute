import assert from "node:assert/strict";
import { before, test } from "node:test";
import { reg } from "../registry.ts";
import { clearAlertHistory, notifyJobStage, notifyStall, setAlerts } from "./completion-alerts.ts";
import { pageAccountBlocked, session } from "./csrf.ts";
import { startLive } from "./live.ts";
import { getNativeBridge } from "./native-bridge.ts";
import { notificationsReady, startNotificationRoutes } from "./notification-routes.ts";

const owner = "owner@example.com";
const principal = "a".repeat(64);
const registered = new Map<string, string>();
const opened: string[] = [];
const taps: string[] = [];
const settle = () => new Promise<void>((resolve) => setImmediate(resolve));
let appExpired = false;
let expireOnTap = "";
let idleAccountStatus = 200;

function revoke() {
  registered.clear();
  taps.length = 0;
}

before(async () => {
  const storage = new Map<string, string>();
  const realminuteNative = {
    postMessage({ id, action, sessionId }: Record<string, string>) {
      if (action === "showNotification") registered.set(id, sessionId);
      if (action === "syncAccount" && idleAccountStatus !== 200) {
        if (idleAccountStatus === 401) revoke();
        const payload = { ok: false, error: "account_unverified" };
        window.dispatchEvent(new CustomEvent("realminute-native-reply", { detail: { id, payload } }));
        return;
      }
      const expired = action === "syncAccount" && appExpired;
      if (expired) revoke();
      const payload = expired ? { ok: false, preserved: true, error: "login_expired" }
        : { ok: true, granted: true, scoped: true, features: ["localNotifications", "notificationRoutes"] };
      window.dispatchEvent(new CustomEvent("realminute-native-reply", { detail: { id, payload } }));
    },
  };
  const realminuteNotifications = {
    async postMessage({ action, requestId }: Record<string, string>) {
      if (action === "clear") revoke();
      if (action === expireOnTap) {
        revoke();
        return "login_expired";
      }
      if (action === "pending") return taps.length > 0;
      if (action === "next") return { requestId: taps[0], sessionId: registered.get(taps[0]) };
      if (action === "confirm") return taps[0] === requestId;
      if (action === "consume") return taps.shift() === requestId && registered.delete(requestId);
    },
  };
  Object.assign(globalThis, {
    localStorage: { getItem: (key: string) => storage.get(key) ?? null, setItem: (k: string, v: string) => storage.set(k, v) },
    window: Object.assign(new EventTarget(), { webkit: { messageHandlers: { realminuteNative, realminuteNotifications } },
      clearTimeout, setTimeout: () => 0 }),
    document: Object.assign(new EventTarget(), { getElementById: () => null }),
    fetch: async () => Response.json({ user: owner }),
  });
  Object.assign(reg, { past: { async openDetail(id: string) { opened.push(id); } } });
  session().userId = owner;
  startNotificationRoutes(clearAlertHistory);
  startLive();
  await setAlerts(true);
  notificationsReady();
});

for (const status of [503, 401]) {
  test(`an idle app account check returning ${status} only retries a retained tap after five seconds`, async (t) => {
    t.mock.timers.enable({ apis: ["setTimeout"] });
    t.mock.method(window, "setTimeout", setTimeout);
    t.mock.method(window, "clearTimeout", clearTimeout);
    revoke();
    opened.length = 0;
    const access: string[] = [];
    globalThis.fetch = async (input) => {
      const id = new URL(String(input), "https://example.com").searchParams.get("id");
      if (id) access.push(id);
      return Response.json(id ? { ok: true, session: { session_id: id } } : { principal });
    };
    registered.set("tap", "finished");
    taps.push("tap");
    idleAccountStatus = status;
    notificationsReady();
    await settle();
    idleAccountStatus = 200;
    t.mock.timers.tick(4999);
    await settle();
    assert.deepEqual({ access, opened }, { access: [], opened: [] });
    t.mock.timers.tick(1);
    await settle();
    const expected = status === 503 ? ["finished"] : [];
    assert.deepEqual(opened, expected);
    assert.deepEqual(access, expected);
    assert.equal(taps.length, 0);
  });
}

for (const [pending, scenario] of [
  ["access", "late access 401 after login"],
  ["queued", "late access 401 while new taps are queued"],
  ["profile", "late profile 401 after login"],
  ["native", "late profile success after app-only expiry"],
  ["next", "late profile success after expiry while checking a tap"],
  ["confirm", "late profile success after expiry while confirming a tap"],
]) {
  test(`only new notifications survive a ${scenario}`, async () => {
    clearAlertHistory();
    revoke();
    opened.length = 0;
    const app = getNativeBridge()!;
    const delayedAccess = pending === "access" || pending === "queued";
    const tapExpiry = pending === "next" || pending === "confirm";
    const appOnly = pending === "native" || tapExpiry;
    let webExpired = false;
    let hold = false;
    let release: ((response: Response) => void) | undefined;
    const access: string[] = [];
    globalThis.fetch = async (input) => {
      if (input === "/auth/session") return Response.json({ user: owner });
      const id = new URL(String(input), "https://example.com").searchParams.get("id");
      if (id) access.push(id);
      if (webExpired) return Response.json({}, { status: 401 });
      if (hold && (!delayedAccess || id)) {
        hold = false;
        return new Promise<Response>((resolve) => { release = resolve; });
      }
      return Response.json(id ? { ok: true, session: { session_id: id } } : { principal });
    };
    document.dispatchEvent(new Event("visibilitychange"));
    await settle();
    if (tapExpiry) {
      notifyStall("tapped", () => {});
      await settle();
    }
    hold = true;
    notifyStall("old", () => {});
    await settle();
    if (delayedAccess) {
      taps.push(...registered.keys());
      notificationsReady();
      await settle();
    }
    assert.ok(release);
    if (tapExpiry) {
      expireOnTap = pending;
      taps.push(...registered.keys());
      notificationsReady();
      await settle();
      expireOnTap = "";
      assert.equal(registered.size, 0);
    } else if (pending === "native") {
      appExpired = true;
      assert.equal((await app.syncAccount())?.ok, false);
      appExpired = false;
    } else {
      webExpired = true;
      notifyStall("expired", () => {});
      await settle();
      assert.ok(pageAccountBlocked());
      webExpired = false;
      document.dispatchEvent(new Event("visibilitychange"));
      await settle();
    }
    assert.ok(!pageAccountBlocked());
    assert.ok((await app.syncAccount())?.ok);
    notifyStall("stall", () => {});
    notifyJobStage("job", "done", () => {}, false, "finished");
    await settle();
    const expected = ["stall", "finished"];
    assert.deepEqual([...registered.values()], expected);
    const tapBoth = () => {
      taps.push(...registered.keys());
      notificationsReady();
    };
    if (pending === "queued") tapBoth();
    release(appOnly ? Response.json({ principal }) : Response.json({}, { status: 401 }));
    await settle();
    const remaining = [...registered.values()];
    if (pending !== "queued") tapBoth();
    await settle();
    assert.deepEqual({ remaining, opened }, { remaining: pending === "queued" ? [] : expected, opened: expected });
    const priorAccess = delayedAccess ? ["old"] : pending === "confirm" ? ["tapped"] : [];
    assert.deepEqual(access, [...priorAccess, ...expected]);
    assert.ok(!pageAccountBlocked());
    webExpired = true;
    notifyStall("current-refusal", () => {});
    await settle();
    assert.ok(pageAccountBlocked());
  });
}
