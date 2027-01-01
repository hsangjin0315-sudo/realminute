import assert from "node:assert/strict";
import { afterEach, describe, it } from "node:test";
import { getNativeBridge, resetNativeBridgeForTest } from "../../lib/native-bridge.ts";
import { initApp } from "../../init.ts";
import { flowStore } from "./flow-store.ts";
import { splitWarning, statusBarModel } from "./note-view.ts";
import { pastStore } from "../past/past-store.ts";
import { cancelRecording, resumeNativeRecording, startRecording, stopRecording } from "./flow.ts";

type Body = Record<string, unknown>;

function installApp(answers: Record<string, Body | null>, features = ["recording", "serverSegmentUpload", "recordingState", "recordingDiscard"]) {
  const target = new EventTarget();
  const posted: string[] = [];
  const requests: string[] = [];
  const ids = new Map<string, unknown>();
  const send = (detail: Body) => target.dispatchEvent(new CustomEvent("realminute-native-reply", { detail }));
  const all: Record<string, Body | null> = {
    getCapabilities: { ok: true, features, serverOrigin: "https://app.example" },
    syncAccount: { ok: true, scoped: true },
    ...answers,
  };
  Object.assign(globalThis, {
    window: {
      location: { origin: "https://app.example", hash: "" },
      setInterval: (fn: () => void, ms: number) => setInterval(fn, ms).unref(),
      clearInterval: globalThis.clearInterval.bind(globalThis),
      addEventListener: target.addEventListener.bind(target),
      removeEventListener: target.removeEventListener.bind(target),
      dispatchEvent: target.dispatchEvent.bind(target),
      webkit: { messageHandlers: { realminuteNative: { postMessage(body: Body) {
        const action = String(body.action);
        posted.push(action);
        ids.set(action, body.id);
        const payload = all[action];
        if (payload) queueMicrotask(() => send({ id: body.id, payload }));
      } } } },
    },
    document: { hidden: false, addEventListener() {} },
    fetch: (url: unknown, init?: { method?: string }) => {
      requests.push(`${init?.method ?? "GET"} ${String(url)}`);
      return new Promise(() => {});
    },
  });
  const event = (name: string, payload: Body) => send({ event: name, payload });
  const answer = (action: string, payload: Body) => send({ id: ids.get(action), payload });
  return { posted, requests, answers: all, event, answer };
}

const recording = (extra: Body = {}) => ({ ok: true, active: true, state: "recording", startedAt: Date.now() - 65_000, micSilent: false, ...extra });
const settle = () => new Promise((resolve) => setTimeout(resolve, 0));
const count = (list: string[], action: string) => list.filter((a) => a === action).length;

afterEach(async () => {
  if (flowStore.get().isRecording) await stopRecording();
  resetNativeBridgeForTest();
  flowStore.set({ isStarting: false, isRecording: false, recStartDisabled: false, recStopDisabled: true,
    recStartLabel: "녹음 시작", uploadDisabled: false, recNotice: "", elapsedSec: 0, micProblem: null, micText: "" });
});

describe("a new page takes over the app's recording", () => {
  it("shows it as recording and stops it once", async () => {
    const app = installApp({ getRecordingState: recording(), stopRecording: { ok: true, saved: true } });
    await resumeNativeRecording();
    const shown = flowStore.get();
    assert.equal(shown.isRecording, true);
    assert.equal(shown.recStopDisabled, false);
    assert.equal(shown.recStartDisabled, true);
    assert.ok(shown.elapsedSec >= 65, `elapsed ${shown.elapsedSec}`);

    await stopRecording();
    assert.equal(flowStore.get().isRecording, false);
    assert.match(flowStore.get().recNotice, /녹음을 저장했습니다/);
    assert.equal(count(app.posted, "stopRecording"), 1);
    assert.equal(count(app.posted, "startRecording"), 0);
  });

  it("keeps following a recording that is interrupted when the page loads", async () => {
    const app = installApp({ getRecordingState: recording({ state: "interrupted" }), stopRecording: { ok: true, saved: true } });
    await resumeNativeRecording();
    assert.equal(flowStore.get().recStopDisabled, false);
    assert.match(flowStore.get().recNotice, /잠시 멈췄습니다/);
    app.event("recordingState", { state: "resumed" });
    assert.match(flowStore.get().recNotice, /이 iPhone에 녹음하고 있습니다/);
    app.event("recordingFinished", { ok: true, saved: true });
    assert.equal(flowStore.get().isRecording, false);
  });

  it("stops and saves without asking the server for minutes while the server never answers", async () => {
    const app = installApp({ getRecordingState: recording(), stopRecording: { ok: true, saved: true } });
    await resumeNativeRecording();
    await stopRecording();
    assert.equal(count(app.posted, "stopRecording"), 1);
    assert.deepEqual(app.requests, []);
  });

  it("shows a result that no page received", async () => {
    installApp({ getRecordingState: { ok: true, active: false, finished: { ok: true, saved: true } } });
    await resumeNativeRecording();
    assert.equal(flowStore.get().isRecording, false);
    assert.match(flowStore.get().recNotice, /녹음을 저장했습니다/);
  });

  it("does not start a second recording when start is pressed before the app answers", async () => {
    const app = installApp({ getRecordingState: recording(), stopRecording: { ok: true, saved: true } });
    const resumed = resumeNativeRecording();
    await startRecording(null, { kind: "mic", deviceId: "" });
    await resumed;
    assert.equal(count(app.posted, "startRecording"), 0);
    assert.equal(flowStore.get().isRecording, true);
  });

  it("takes over when start finds the app already recording", async () => {
    const app = installApp({ startRecording: { ok: false, error: "already_recording" }, getRecordingState: recording(), stopRecording: { ok: true, saved: true } });
    await startRecording(null, { kind: "mic", deviceId: "" });
    assert.equal(flowStore.get().isRecording, true);
    assert.equal(flowStore.get().isStarting, false);
    await stopRecording();
    assert.equal(count(app.posted, "stopRecording"), 1);
  });

  it("does not ask an app that cannot answer", async () => {
    const app = installApp({}, ["recording", "serverSegmentUpload"]);
    await resumeNativeRecording();
    assert.equal(count(app.posted, "getRecordingState"), 0);
    assert.equal(flowStore.get().isRecording, false);
  });

  it("asks as soon as the app screen starts", async () => {
    installApp({ getRecordingState: recording(), stopRecording: { ok: true, saved: true } });
    globalThis.fetch = async () => new Response("{}", { status: 404 });
    initApp();
    await settle();
    assert.equal(flowStore.get().isRecording, true);
  });
});

describe("cancelling the app's recording", () => {
  const discarded = { ok: true, saved: true, discarding: true };

  for (const [screen, open] of [
    ["a reloaded page", () => resumeNativeRecording()],
    ["the page that started it", () => startRecording(null, { kind: "mic", deviceId: "" })],
  ] as const) {
    it(`on ${screen} stops the app and asks it to discard`, async () => {
      const app = installApp({ startRecording: { ok: true }, getRecordingState: recording(), discardRecording: discarded });
      await open();
      await cancelRecording();
      assert.equal(count(app.posted, "discardRecording"), 1);
      assert.equal(count(app.posted, "stopRecording"), 0);
      assert.equal(flowStore.get().isRecording, false);
      assert.match(flowStore.get().recNotice, /휴지통/);
    });
  }

  it("keeps showing the recording until the app says it stopped", async () => {
    const app = installApp({ getRecordingState: recording(), discardRecording: null });
    await resumeNativeRecording();
    const cancelled = cancelRecording();
    await settle();
    assert.equal(flowStore.get().isRecording, true);
    assert.doesNotMatch(flowStore.get().stateText, /취소했습니다/);
    app.answer("discardRecording", { ok: false, error: "busy" });
    await cancelled;
    assert.equal(flowStore.get().isRecording, true);
    assert.equal(flowStore.get().recStopDisabled, false);
    assert.match(flowStore.get().recNotice, /멈추지 못했습니다/);
    app.answers.stopRecording = { ok: true, saved: true };
  });

  it("on an app that cannot discard stops it and says it was saved", async () => {
    const app = installApp({ getRecordingState: recording(), stopRecording: { ok: true, saved: true } },
      ["recording", "serverSegmentUpload", "recordingState"]);
    await resumeNativeRecording();
    await cancelRecording();
    assert.equal(count(app.posted, "stopRecording"), 1);
    assert.equal(flowStore.get().isRecording, false);
    assert.match(flowStore.get().recNotice, /저장했습니다/);
  });

  it("before the app answers the start discards what the app then starts", async () => {
    const app = installApp({ startRecording: null, discardRecording: discarded });
    const started = startRecording(null, { kind: "mic", deviceId: "" });
    while (!app.posted.includes("startRecording")) await settle();
    await cancelRecording();
    app.answer("startRecording", { ok: true });
    await started;
    assert.equal(count(app.posted, "discardRecording"), 1);
    assert.equal(flowStore.get().isRecording, false);
  });
});

describe("quick recording on an open page", () => {
  const visible = () => statusBarModel(flowStore.get()).messages.map(m => splitWarning(m.text).head).join("\n");
  const pause = { state: "interrupted", manual: true };
  const progress = { recordingKey: "current", state: "uploading", message: "서버에 올리는 중 · 0:10까지 서버에 있습니다." };
  const login = { recordingKey: "current", state: "login", message: "로그인이 만료돼 올리기를 잠시 멈췄습니다. 다시 로그인하세요." };

  it("keeps the matching login warning that arrives before a paused snapshot", async () => {
    const app = installApp({ getRecordingState: null, stopRecording: { ok: true, saved: true } });
    const pending = resumeNativeRecording();
    await settle();
    app.event("segmentUploadState", login);
    app.event("segmentUploadState", { ...login, recordingKey: "other", message: "다른 녹음" });
    app.answer("getRecordingState", recording({ recordingKey: "current", ...pause }));
    await pending;
    assert.match(visible(), /잠금 화면.*재개/);
    assert.match(visible(), /로그인이 만료/);
    assert.doesNotMatch(visible(), /다른 녹음/);
    app.event("segmentUploadState", progress);
    assert.match(visible(), /로그인이 만료/);
    await getNativeBridge()!.syncAccount();
    assert.doesNotMatch(visible(), /로그인/);
    assert.match(visible(), /재개/);
  });

  it("keeps login and resume instructions through automatic connection retries", async () => {
    const app = installApp({
      getRecordingState: recording({ recordingKey: "current", ...pause }), stopRecording: { ok: true, saved: true },
    });
    await resumeNativeRecording();
    app.event("segmentUploadState", login);
    for (let i = 0; i < 2; i++) {
      app.event("segmentUploadState", { recordingKey: "current", state: "retrying", message: "서버에 닿지 않아 iPhone에 모으고 있습니다." });
      assert.match(visible(), /잠금 화면.*재개/);
      assert.match(visible(), /서버에 닿지 않아/);
      assert.match(visible(), /로그인이 만료/);
    }
    app.answers.syncAccount = { ok: true, scoped: true, offline: true };
    await getNativeBridge()!.syncAccount();
    assert.match(visible(), /로그인이 만료/);
    app.answers.syncAccount = { ok: true, scoped: true };
    await getNativeBridge()!.syncAccount();
    assert.doesNotMatch(visible(), /로그인/);
    assert.match(visible(), /서버에 닿지 않아/);
    app.event("segmentUploadState", progress);
    assert.doesNotMatch(visible(), /서버에 닿지 않아/);
    assert.match(visible(), /재개/);
  });

  for (const restored of [false, true]) {
    it("keeps the resume action through repeated upload progress " + (restored ? "after reload" : "after pause"), async () => {
      const app = installApp({
        getRecordingState: recording({ recordingKey: "current", ...(restored ? pause : {}) }),
        stopRecording: { ok: true, saved: true },
      });
      await resumeNativeRecording();
      if (!restored) app.event("recordingState", pause);
      const since = flowStore.get().pausedSince;
      app.event("segmentUploadState", { ...login, recordingKey: "other" });
      assert.doesNotMatch(visible(), /로그인/);
      for (let i = 0; i < 2; i++) {
        app.event("segmentUploadState", progress);
        assert.match(visible(), /잠금 화면.*재개/);
        assert.equal(flowStore.get().pausedSince, since);
        assert.equal(flowStore.get().recStopDisabled, false);
      }
      app.event("recordingState", { state: "resumed" });
      assert.doesNotMatch(visible(), /재개/);
      app.event("recordingState", pause);
      assert.match(visible(), /재개/);
      await stopRecording();
      assert.doesNotMatch(visible(), /재개/);
      assert.match(visible(), /저장했습니다/);
    });
  }

  for (const first of ["login", "pause"]) {
    it("shows both actions until verification when the first event is " + first, async () => {
      const app = installApp({ getRecordingState: recording({ recordingKey: "current" }), stopRecording: { ok: true, saved: true } });
      await resumeNativeRecording();
      if (first === "login") app.event("segmentUploadState", login);
      app.event("recordingState", pause);
      if (first === "pause") app.event("segmentUploadState", login);
      const both = () => {
        assert.match(visible(), /잠금 화면.*재개/);
        assert.match(visible(), /로그인이 만료/);
        assert.equal(visible().match(/재개/g)?.length, 1);
      };
      both();
      app.event("segmentUploadState", progress);
      app.event("recordingState", pause);
      both();
      app.event("systemAudioState", { state: "stopped", message: "시스템 소리가 멈췄습니다." });
      both();
      assert.match(visible(), /시스템 소리/);
      await getNativeBridge()!.syncAccount();
      assert.doesNotMatch(visible(), /로그인/);
      assert.match(visible(), /재개/);
      app.event("recordingFinished", { ok: true, partial: true, gapSeconds: 2 });
      assert.doesNotMatch(visible(), /재개|시스템 소리/);
      assert.match(flowStore.get().recNotice, /2초 빠짐/);
    });
  }

  it("keeps manual pause after a failed discard and clears it on successful discard", async () => {
    const app = installApp({
      getRecordingState: recording(pause), discardRecording: { ok: false, error: "busy" }, stopRecording: { ok: true, saved: true },
    });
    await resumeNativeRecording();
    await cancelRecording();
    assert.match(visible(), /재개/);
    assert.match(visible(), /멈추지 못했습니다/);
    app.answers.discardRecording = { ok: true, saved: true, discarding: true };
    await cancelRecording();
    assert.doesNotMatch(visible(), /재개/);
  });

  it("offers stop and save, follows manual pause and accepts the next start", async () => {
    const app = installApp({ getRecordingState: { ok: true, active: false }, stopRecording: { ok: true, saved: true } });
    await resumeNativeRecording();
    app.answers.getRecordingState = recording();
    app.event("recordingState", { state: "recording" });
    await settle();
    assert.equal(flowStore.get().isRecording, true, "shortcut start was ignored");
    assert.equal(flowStore.get().recStopDisabled, false);
    assert.equal(flowStore.get().recStartDisabled, true);
    app.event("recordingState", { state: "interrupted", manual: true });
    assert.match(flowStore.get().recNotice, /재개/);
    assert.match(splitWarning(flowStore.get().recNotice).head, /재개/);
    assert.equal(flowStore.get().paused, true);
    assert.doesNotMatch(flowStore.get().recNotice, /통화|Siri/);
    app.event("recordingState", { state: "resumed" });
    assert.match(flowStore.get().recNotice, /녹음하고 있습니다/);
    await stopRecording();
    assert.equal(count(app.posted, "stopRecording"), 1);
    assert.equal(count(app.posted, "startRecording"), 0);
    assert.match(flowStore.get().recNotice, /저장했습니다/);
    app.answers.getRecordingState = recording({ state: "interrupted", manual: true });
    app.event("recordingState", { state: "recording" });
    await settle();
    assert.match(flowStore.get().recNotice, /재개/);
    app.event("recordingFinished", { ok: true, saved: true });
    assert.equal(flowStore.get().isRecording, false);
    assert.equal(flowStore.get().recStartDisabled, false);
    assert.equal(flowStore.get().paused, false);
    assert.equal(flowStore.get().pausedSince, null);
    assert.equal(pastStore.get().localView, false);
  });

  it("refreshes when an older idle snapshot arrives after the start event", async () => {
    const app = installApp({ getRecordingState: null, stopRecording: { ok: true, saved: true } });
    const pending = resumeNativeRecording();
    await settle();
    app.answers.getRecordingState = recording();
    app.event("recordingState", { state: "recording" });
    app.answer("getRecordingState", { ok: true, active: false });
    await pending;
    await settle();
    assert.equal(flowStore.get().isRecording, true, "idle snapshot hid the shortcut recording");
  });

  it("keeps a late active snapshot from reopening a finished recording", async () => {
    const app = installApp({ getRecordingState: null, stopRecording: { ok: true, saved: true } });
    const pending = resumeNativeRecording();
    await settle();
    app.answers.getRecordingState = { ok: true, active: false };
    app.event("recordingFinished", { ok: true, saved: true });
    app.answer("getRecordingState", recording());
    await pending;
    await settle();
    assert.equal(flowStore.get().isRecording, false, "finished recording reopened");
    assert.match(flowStore.get().recNotice, /저장했습니다/);
  });
});
