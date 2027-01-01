import assert from "node:assert/strict";
import { afterEach, describe, it } from "node:test";
import { getNativeBridge, resetNativeBridgeForTest } from "../../lib/native-bridge.ts";
import { flowStore } from "./flow-store.ts";
import { micProblemText } from "./mic-silence.ts";
import { statusBarModel } from "./note-view.ts";
import { closeState, startRecording, stopRecording } from "./flow.ts";

interface MockBridge {
  posted: Array<Record<string, unknown>>;
  reply: (detail: Record<string, unknown>) => void;
  setResponder: (fn: (body: Record<string, unknown>) => Record<string, unknown> | null) => void;
}

function installMockApp(origin: string): MockBridge {
  const target = new EventTarget();
  const posted: Array<Record<string, unknown>> = [];
  let responder: (body: Record<string, unknown>) => Record<string, unknown> | null = () => null;
  let getUserMediaCalls = 0;

  const reply = (detail: Record<string, unknown>) => {
    target.dispatchEvent(new CustomEvent("realminute-native-reply", { detail }));
  };

  (globalThis as Record<string, unknown>).window = {
    location: { origin },
    setInterval: globalThis.setInterval.bind(globalThis),
    clearInterval: globalThis.clearInterval.bind(globalThis),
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
              queueMicrotask(() => reply({ id: body.id, payload }));
            }
          },
        },
      },
    },
  };
  Object.defineProperty(globalThis, "navigator", {
    configurable: true,
    value: {
      onLine: true,
      mediaDevices: {
        getUserMedia: async () => {
          getUserMediaCalls += 1;
          throw new Error(`getUserMedia should not be called (${getUserMediaCalls})`);
        },
      },
    },
  });
  return {
    posted,
    reply,
    setResponder(fn) {
      responder = fn;
    },
  };
}

afterEach(() => {
  resetNativeBridgeForTest();
  flowStore.set({
    isStarting: false,
    isRecording: false,
    recStartDisabled: false,
    recStopDisabled: true,
    recStartLabel: "녹음 시작",
    uploadDisabled: false,
    recNotice: "",
    elapsedSec: 0,
  });
  delete (globalThis as Record<string, unknown>).window;
});

describe("flow native server-mode recording", () => {
  it("uses native recording and relays events when app supports serverSegmentUpload", async () => {
    const app = installMockApp("https://app.example");
    app.setResponder((body) => {
      switch (body.action) {
        case "getCapabilities":
          return {
            ok: true,
            platform: "ios",
            features: ["recording", "backgroundRecording", "serverSegmentUpload"],
            serverOrigin: "https://app.example",
          };
        case "syncAccount":
          return { ok: true, scoped: true };
        case "startRecording":
          return { ok: true, backgroundSupported: true };
        case "stopRecording":
          return null;
        default:
          return null;
      }
    });

    await startRecording(null, { kind: "mic", deviceId: "" });
    assert.equal(flowStore.get().isRecording, true);
    assert.deepEqual(
      app.posted.map((p) => p.action),
      ["getCapabilities", "syncAccount", "startRecording"],
    );

    app.reply({ event: "recordingState", payload: { state: "interrupted" } });
    assert.match(flowStore.get().recNotice, /잠시 멈췄습니다/);

    app.reply({
      event: "segmentUploadState",
      payload: { state: "uploading", message: "서버에 올리는 중 · 0:10까지 서버에 있습니다." },
    });
    assert.match(flowStore.get().recNotice, /서버에 올리는 중/);

    const stopped = stopRecording();
    const request = app.posted.at(-1);
    assert.equal(request?.action, "stopRecording");
    assert.equal(closeState(), "unstored");
    app.reply({ id: request?.id, payload: { ok: true, saved: true, partial: false, gapSeconds: 2 } });
    await stopped;
    assert.equal(closeState(), "free");
    assert.equal(flowStore.get().isRecording, false);
    assert.equal(app.posted.at(-1)?.action, "stopRecording");
    assert.match(flowStore.get().recNotice, /중간에 약 2초 빠짐/);
  });

  it("shows the web recorder's silent-microphone warning while the app reports silence", async () => {
    const app = installMockApp("https://app.example");
    app.setResponder((body) => {
      switch (body.action) {
        case "getCapabilities":
          return { ok: true, features: ["recording", "serverSegmentUpload"], serverOrigin: "https://app.example" };
        case "syncAccount":
          return { ok: true, scoped: true };
        case "startRecording":
          return { ok: true };
        case "stopRecording":
          return { ok: true, saved: true };
        default:
          return null;
      }
    });
    const silence = (silent: boolean) => app.reply({ event: "micSilence", payload: { silent } });
    const warning = micProblemText("quiet", "", 0);

    await startRecording(null, { kind: "mic", deviceId: "" });
    silence(true);
    assert.equal(flowStore.get().micText, warning);
    assert.ok(statusBarModel(flowStore.get()).messages.some((m) => m.text === warning && m.tone === "danger"));
    silence(false);
    assert.equal(flowStore.get().micText, "");

    silence(true);
    app.reply({ event: "recordingState", payload: { state: "interrupted" } });
    assert.equal(flowStore.get().micText, "");

    silence(true);
    await stopRecording();
    assert.equal(flowStore.get().micProblem, null);
    silence(true);
    assert.equal(flowStore.get().micText, "");

    await startRecording(null, { kind: "mic", deviceId: "" });
    silence(true);
    app.reply({ event: "recordingFinished", payload: { ok: true, saved: true } });
    assert.equal(flowStore.get().micText, "");
  });

  it("ignores segmentUploadState from a previous recordingKey", async () => {
    const app = installMockApp("https://app.example");
    app.setResponder((body) => {
      switch (body.action) {
        case "getCapabilities":
          return {
            ok: true,
            platform: "ios",
            features: ["recording", "backgroundRecording", "serverSegmentUpload"],
            serverOrigin: "https://app.example",
          };
        case "syncAccount":
          return { ok: true, scoped: true };
        case "startRecording":
          return { ok: true, backgroundSupported: true, recordingKey: "rec-new" };
        case "stopRecording":
          return { ok: true, saved: true, partial: false, gapSeconds: 0 };
        default:
          return null;
      }
    });

    await startRecording(null, { kind: "mic", deviceId: "" });
    const activeNotice = flowStore.get().recNotice;

    try {
      app.reply({
        event: "segmentUploadState",
        payload: { state: "completed", message: "서버에 저장함 (녹취록은 아직 만들지 않음)", recordingKey: "rec-old" },
      });
      assert.equal(flowStore.get().recNotice, activeNotice);

      app.reply({
        event: "segmentUploadState",
        payload: { state: "uploading", message: "서버에 올리는 중 · 0:10까지 서버에 있습니다.", recordingKey: "rec-new" },
      });
      assert.match(flowStore.get().recNotice, /0:10까지/);
    } finally {
      await stopRecording();
    }
  });

  it("refuses to start native recording when syncAccount fails", async () => {
    const app = installMockApp("https://app.example");
    app.setResponder((body) => {
      switch (body.action) {
        case "getCapabilities":
          return {
            ok: true,
            platform: "ios",
            features: ["recording", "serverSegmentUpload"],
            serverOrigin: "https://app.example",
          };
        case "syncAccount":
          return { ok: false, error: "account_unverified" };
        default:
          return null;
      }
    });

    await startRecording(null, { kind: "mic", deviceId: "" });
    assert.equal(flowStore.get().isRecording, false);
    assert.equal(app.posted.some((p) => p.action === "startRecording"), false);
    assert.match(flowStore.get().recNotice, /계정을 확인하지 못해/);
  });

  it("leaves old apps without serverSegmentUpload on the web MediaRecorder path", async () => {
    const app = installMockApp("https://app.example");
    app.setResponder((body) => {
      if (body.action === "getCapabilities") {
        return {
          ok: true,
          platform: "ios",
          features: ["recording"],
          serverOrigin: "https://app.example",
        };
      }
      return null;
    });

    await startRecording(null, { kind: "mic", deviceId: "" });
    assert.equal(app.posted.map((p) => p.action).join(","), "getCapabilities");
    assert.equal(flowStore.get().isRecording, false);
  });

  it("records into the prepared meeting and lets go of it when the recording ends", async () => {
    const app = installMockApp("https://app.example");
    app.setResponder((body) => {
      switch (body.action) {
        case "getCapabilities":
          return { ok: true, features: ["recording", "serverSegmentUpload"], serverOrigin: "https://app.example" };
        case "syncAccount":
          return { ok: true, scoped: true };
        case "startRecording":
          return { ok: true, recordingKey: "rec-1" };
        case "stopRecording":
          return { ok: true, saved: true };
        default:
          return null;
      }
    });
    flowStore.set({ preparedSid: "prepared-meeting-1" });

    await startRecording(null, { kind: "mic", deviceId: "" });
    const sent = app.posted.find((p) => p.action === "startRecording")?.startFields as Record<string, string>;
    assert.equal(sent.prepared_session_id, "prepared-meeting-1");
    assert.ok(sent.speech_language && sent.audience && sent.meeting_date && sent.time_zone);

    app.reply({ event: "segmentUploadState", payload: { state: "login", message: "다시 로그인하면 이어서 올립니다." } });
    assert.match(flowStore.get().recNotice, /다시 로그인/);

    await stopRecording();
    assert.equal(flowStore.get().preparedSid, null);

    app.reply({ event: "segmentUploadState", payload: { state: "login", message: "로그인이 만료됐습니다.", recordingKey: "rec-1" } });
    assert.match(flowStore.get().recNotice, /로그인이 만료/);
  });

  it("starts recording while the account check from opening the app is still running", async () => {
    const app = installMockApp("https://app.example");
    const syncs: string[] = [];
    app.setResponder((body) => {
      switch (body.action) {
        case "getCapabilities":
          return { ok: true, features: ["recording", "serverSegmentUpload"], serverOrigin: "https://app.example" };
        case "syncAccount":
          syncs.push(String(body.id));
          if (syncs.length === 1) {
            setTimeout(() => app.reply({ id: syncs.at(0), payload: { ok: true, scoped: true } }), 20);
          }
          return null;
        case "startRecording":
          return { ok: true };
        case "stopRecording":
          return { ok: true, saved: true };
        default:
          return null;
      }
    });

    const opening = getNativeBridge()!.syncAccount();
    await startRecording(null, { kind: "mic", deviceId: "" });
    assert.equal((await opening)?.ok, true);
    assert.equal(flowStore.get().isRecording, true);
    assert.equal(syncs.length, 1);
    await stopRecording();
  });
});

describe("Android microphone recording without server upload", () => {
  function android(answers: Record<string, Record<string, unknown>>) {
    const app = installMockApp("https://app.example");
    app.setResponder(({ action }) => action === "getCapabilities"
      ? { ok: true, platform: "android", serverOrigin: "https://app.example",
          features: ["recording", "backgroundRecording", "recordingState", "recordingDiscard", "localNotifications"] }
      : answers[String(action)] ?? { ok: false });
    return () => app.posted.map(({ action }) => action);
  }

  it("waits for permission, retries a denial and saves only on the device", async () => {
    const answers = {
      syncAccount: { ok: true, scoped: true },
      startRecording: { ok: false, error: "permission_denied" } as Record<string, unknown>,
      stopRecording: { ok: true, saved: true },
    };
    const actions = android(answers);
    const start = () => startRecording(null, { kind: "mic", deviceId: "" });
    await start();
    assert.deepEqual(actions(), ["getCapabilities", "syncAccount", "startRecording"]);
    assert.match(flowStore.get().recNotice, /마이크/);
    assert.equal(flowStore.get().isRecording, false);
    assert.equal(flowStore.get().recStartDisabled, false);

    answers.startRecording = { ok: true, recordingKey: "demo-local" };
    await start();
    const active = flowStore.get();
    await stopRecording();
    assert.equal(active.isRecording, true);
    assert.equal(active.recStopDisabled, false);
    assert.match(active.recNotice, /이 기기/);
    assert.doesNotMatch(active.recNotice, /iPhone|바로 올리/);
    assert.deepEqual(actions().slice(3), ["syncAccount", "startRecording", "stopRecording"]);
    assert.equal(flowStore.get().isRecording, false);
    assert.equal(flowStore.get().recStartDisabled, false);
    assert.match(flowStore.get().recNotice, /이 기기.*저장/);
    assert.doesNotMatch(flowStore.get().recNotice, /회의 목록|iPhone/);
  });

  it("does not start without a verified account", async () => {
    const actions = android({ syncAccount: { ok: true, scoped: false } });
    await startRecording(null, { kind: "mic", deviceId: "" });
    assert.deepEqual(actions(), ["getCapabilities", "syncAccount"]);
    assert.equal(flowStore.get().isRecording, false);
    assert.match(flowStore.get().recNotice, /계정/);
  });

  it("offers the Android settings after notification denial", async () => {
    const { setAlerts } = await import("../../lib/completion-alerts.ts");
    android({ requestNotifications: { ok: true, granted: false } });
    const notice = await setAlerts(true);
    assert.match(notice, /설정.*다시/);
    assert.doesNotMatch(notice, /iOS|iPhone|브라우저/);
  });
});
