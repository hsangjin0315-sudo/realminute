import { test, afterEach } from "node:test";
import assert from "node:assert/strict";
import { alertsEnabled, clearAlertHistory, notifyJobStage, notifyRecordingSilence, notifyStall, setAlerts } from "./completion-alerts.ts";
import { resetNativeBridgeForTest } from "./native-bridge.ts";

const oldNotification = globalThis.Notification;
const oldStorage = globalThis.localStorage;

interface FakeIos {
  posted: Array<Record<string, unknown>>;
  reply: (payload: Record<string, unknown>, body: Record<string, unknown>) => void;
  target: EventTarget;
}

function fakeIos({ features = ["localNotifications"], granted = true, answer = true,
  showReply }: { features?: string[]; granted?: boolean; answer?: boolean;
    showReply?: (body: Record<string, unknown>, call: number) => Record<string, unknown> } = {}): FakeIos {
  const values = new Map<string, string>();
  Object.defineProperty(globalThis, "localStorage", {
    configurable: true,
    value: {
      getItem: (k: string) => values.get(k) ?? null,
      setItem: (k: string, v: string) => { values.set(k, v); },
      removeItem: (k: string) => { values.delete(k); },
    },
  });
  Object.defineProperty(globalThis, "Notification", { configurable: true, value: undefined });
  const target = new EventTarget();
  const posted: Array<Record<string, unknown>> = [];
  let showCalls = 0;
  const reply = (payload: Record<string, unknown>, body: Record<string, unknown>) => {
    target.dispatchEvent(new CustomEvent("realminute-native-reply", { detail: { id: body.id, payload } }));
  };
  (globalThis as Record<string, unknown>).window = {
    location: { origin: "https://example.com" },
    addEventListener: target.addEventListener.bind(target),
    removeEventListener: target.removeEventListener.bind(target),
    dispatchEvent: target.dispatchEvent.bind(target),
    webkit: {
      messageHandlers: {
        realminuteNative: {
          postMessage(body: Record<string, unknown>) {
            posted.push(body);
            setTimeout(() => {
              if (body.action === "getCapabilities") reply({ ok: true, features, serverOrigin: "https://example.com" }, body);
              else if (body.action === "showNotification") {
                const payload = showReply ? showReply(body, ++showCalls) : { ok: answer };
                reply(payload, body);
              } else if (answer) reply({ ok: true, ...(body.action === "requestNotifications" ? { granted } : {}) }, body);
            }, 0);
          },
        },
      },
    },
  };
  return { posted, reply, target };
}

afterEach(() => {
  resetNativeBridgeForTest();
  delete (globalThis as Record<string, unknown>).window;
  Object.defineProperty(globalThis, "Notification", { configurable: true, value: oldNotification });
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: oldStorage });
});

test("with the iOS capability, opting in requests native permission and jobs show native alerts", async () => {
  const ios = fakeIos();
  const message = await setAlerts(true);
  assert.equal(alertsEnabled(), true);
  assert.match(message, /완료/);
  assert.doesNotMatch(message, /브라우저/);
  assert.equal(ios.posted.some((p) => p.action === "requestNotifications"), true);

  notifyJobStage("demo-job", "done", () => {});
  notifyJobStage("demo-job", "done", () => {});
  notifyJobStage("demo-job", "awaiting_answer", () => {});
  notifyRecordingSilence("마이크 소리가 없습니다");
  notifyStall("demo-session", () => {});
  const shown = ios.posted.filter((p) => p.action === "showNotification");
  assert.equal(shown.length, 4, "one notification per event");
  assert.equal(new Set(shown.map((p) => p.tag)).size, 4, "distinct opaque tags");
  for (const item of shown) assert.match(item.tag as string, /^rm-[0-9a-f]{16}$/);
  assert.equal(shown[0].title, "회의록 작성 완료");

  await setAlerts(false);
  assert.equal(alertsEnabled(), false);
  const before = ios.posted.length;
  notifyJobStage("other-job", "failed", () => {});
  assert.equal(ios.posted.length, before);
});

test("denied iOS permission keeps alerts off and names the iOS setting, not the browser", async () => {
  const ios = fakeIos({ granted: false });
  const message = await setAlerts(true);
  assert.equal(alertsEnabled(), false);
  assert.match(message, /iOS 설정/);
  assert.match(message, /완료/);
  assert.doesNotMatch(message, /브라우저/);
  assert.equal(ios.posted.some((p) => p.action === "requestNotifications"), true);
  assert.equal(ios.posted.some((p) => p.action === "showNotification"), false);
});

test("a failed native request stays off and asks to retry", async () => {
  fakeIos({ answer: false });
  const message = await setAlerts(true);
  assert.equal(alertsEnabled(), false);
  assert.match(message, /다시/);
  assert.doesNotMatch(message, /이 브라우저는 작업 알림을 지원하지 않습니다/);
});

test("without a bridge or Notification API, the message points to on-screen updates in plain words", async () => {
  Object.defineProperty(globalThis, "localStorage", {
    configurable: true,
    value: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  });
  Object.defineProperty(globalThis, "Notification", { configurable: true, value: undefined });
  (globalThis as Record<string, unknown>).window = { location: { origin: "https://example.com" } };
  const message = await setAlerts(true);
  assert.equal(alertsEnabled(), false);
  assert.doesNotMatch(message, /이 브라우저는 작업 알림을 지원하지 않습니다/);
  assert.doesNotMatch(message, /브라우저/);
  assert.match(message, /화면/);
});

test("native tags stay inside the bridge boundary for Korean titles and paired device IDs", async () => {
  const ios = fakeIos();
  await setAlerts(true);
  const keys = [
    "minutes_20261230_105955_회의_04c58d04:done",
    "minutes_20261230_105955_예시회의_9b63caa2:awaiting_answer",
    "minutes_20261230_105955_meeting-622cf696349dc0faec35ff609f93946b_65fd29dc:done",
    "stall:20261230_105955_meeting-622cf696349dc0faec35ff609f93946b",
  ];
  for (const key of keys) {
    if (key.startsWith("stall:")) notifyStall(key.slice(6), () => {});
    else notifyJobStage(key.slice(0, key.lastIndexOf(":")), key.slice(key.lastIndexOf(":") + 1), () => {});
  }
  const tags = ios.posted.filter((p) => p.action === "showNotification").map((p) => p.tag as string);
  assert.equal(tags.length, keys.length);
  for (const tag of tags) {
    assert.match(tag, /^[0-9A-Za-z_:-]{1,64}$/, `bridge accepts ${tag}`);
  }
  assert.equal(new Set(tags).size, tags.length, "each event gets its own tag");
});

test("a tapped native notification opens only its meeting and sign-out clears open handlers", async () => {
  const ios = fakeIos();
  await setAlerts(true);
  let opened = "";
  notifyJobStage("first-job", "done", () => { opened = "first"; });
  notifyJobStage("second-job", "done", () => { opened = "second"; });
  const [first, second] = ios.posted.filter((p) => p.action === "showNotification");
  const tap = (tag: string) => ios.target.dispatchEvent(new CustomEvent("realminute-native-reply", {
    detail: { event: "notificationOpened", payload: { tag } },
  }));
  tap(second.tag as string);
  assert.equal(opened, "second");
  opened = "";
  tap(first.tag as string);
  assert.equal(opened, "first");
  notifyJobStage("third-job", "done", () => { opened = "third"; });
  const third = ios.posted.filter((p) => p.action === "showNotification")[2];
  const self = (globalThis as Record<string, unknown>).window as { dispatchEvent: (e: Event) => void };
  self.dispatchEvent(new Event("minutes-logout"));
  opened = "";
  tap(third.tag as string);
  assert.equal(opened, "", "no meeting opens for a notification from a previous account");
});

test("a failed native post is not recorded as sent and a later call retries", async () => {
  const ios = fakeIos({ showReply: (_body, call) => ({ ok: call > 1 }) });
  await setAlerts(true);
  let opened = "";
  notifyJobStage("retry-job", "done", () => { opened = "yes"; });
  await new Promise((resolve) => setTimeout(resolve, 20));
  notifyJobStage("retry-job", "done", () => { opened = "yes"; });
  await new Promise((resolve) => setTimeout(resolve, 20));
  const shown = ios.posted.filter((p) => p.action === "showNotification");
  assert.equal(shown.length, 2, "the failed event can be retried");
  ios.target.dispatchEvent(new CustomEvent("realminute-native-reply", {
    detail: { event: "notificationOpened", payload: { tag: shown[1].tag } },
  }));
  assert.equal(opened, "yes");
});

test("late failures from the expired login cannot duplicate the new alerts", async () => {
  const ios = fakeIos({ showReply: (_body, call) => ({ ok: call > 2 }) });
  await setAlerts(true);
  const notify = () => {
    notifyStall("same-stall", () => {});
    notifyJobStage("same-job", "done", () => {});
  };
  notify();
  clearAlertHistory();
  notify();
  await new Promise((resolve) => setTimeout(resolve, 0));
  notify();
  assert.equal(ios.posted.filter((p) => p.action === "showNotification").length, 4);
});
