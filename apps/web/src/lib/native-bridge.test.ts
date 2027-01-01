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
  const win = {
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
  (globalThis as Record<string, unknown>).window = win;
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

describe("native-bridge", () => {
  it("does not reuse an account check from before notification revocation", async () => {
    const env = installFakeWebKit("https://example.com");
    const bridge = getNativeBridge()!;
    const previous = bridge.syncAccount();
    await bridge.notificationRoute("clear");
    const current = bridge.syncAccount();
    assert.equal(env.posted.length, 2);
    env.reply({ id: env.posted[0].id, payload: { ok: false } });
    await previous;
    assert.equal(bridge.syncAccount(), current);
    env.reply({ id: env.posted[1].id, payload: { ok: true, scoped: true } });
    assert.equal((await current)?.scoped, true);
  });

  it("returns null in a normal browser without webkit handler", () => {
    (globalThis as Record<string, unknown>).window = { location: { origin: "https://example.com" } };
    assert.equal(getNativeBridge(), null);
  });

  it("checks matching origin and reports capabilities including serverSegmentUpload", async () => {
    const env = installFakeWebKit("https://example.com");
    const bridge = getNativeBridge();
    assert.ok(bridge);

    const capPromise = bridge.getCapabilities();
    assert.equal(env.posted.length, 1);
    assert.equal(env.posted[0].action, "getCapabilities");
    env.reply({
      id: env.posted[0].id,
      payload: {
        ok: true,
        platform: "ios",
        version: "0.2",
        features: ["recording", "backgroundRecording", "serverSegmentUpload"],
        serverOrigin: "https://example.com",
      },
    });
    const caps = await capPromise;
    assert.equal(caps?.ok, true);
    assert.equal(await bridge.hasCapability("recording"), true);
    assert.equal(await bridge.hasCapability("serverSegmentUpload"), true);
  });

  it("returns false for serverSegmentUpload on old apps", async () => {
    const env = installFakeWebKit("https://example.com");
    const bridge = getNativeBridge()!;
    const capPromise = bridge.hasCapability("serverSegmentUpload");
    env.reply({
      id: env.posted[0].id,
      payload: {
        ok: true,
        platform: "ios",
        version: "0.1",
        features: ["recording"],
        serverOrigin: "https://example.com",
      },
    });
    assert.equal(await capPromise, false);
  });

  it("rejects bridge and blocks events when serverOrigin does not match page origin", async () => {
    const env = installFakeWebKit("https://example.com");
    const bridge = getNativeBridge()!;
    let stateSeen = false;
    bridge.onRecordingState(() => { stateSeen = true; });

    const capPromise = bridge.getCapabilities();
    env.reply({
      id: env.posted[0].id,
      payload: {
        ok: true,
        platform: "ios",
        features: ["recording", "serverSegmentUpload"],
        serverOrigin: "https://other.example",
      },
    });
    assert.equal(await capPromise, null);
    assert.equal(await bridge.syncAccount(), null);
    env.reply({ event: "recordingState", payload: { state: "interrupted" } });
    assert.equal(stateSeen, false);
  });

  it("rejects bridge and blocks events when serverOrigin is missing", async () => {
    const env = installFakeWebKit("https://example.com");
    const bridge = getNativeBridge()!;
    let stateSeen = false;
    bridge.onRecordingState(() => { stateSeen = true; });

    const capPromise = bridge.getCapabilities();
    env.reply({
      id: env.posted[0].id,
      payload: {
        ok: true,
        platform: "ios",
        features: ["recording", "serverSegmentUpload"],
      },
    });
    assert.equal(await capPromise, null);
    assert.equal(await bridge.syncAccount(), null);
    env.reply({ event: "recordingState", payload: { state: "interrupted" } });
    assert.equal(stateSeen, false);
  });

  it("delivers recordingState, segmentUploadState, and recordingFinished events", async () => {
    const env = installFakeWebKit("https://example.com");
    const bridge = getNativeBridge()!;
    const events: string[] = [];
    bridge.onRecordingState((e) => events.push(`state:${e.state}`));
    bridge.onSegmentUploadState((e) => events.push(`upload:${e.state}:${e.message}`));
    bridge.onRecordingFinished((e) => events.push(`done:${e.saved}:${e.gapSeconds}`));

    env.reply({ event: "recordingState", payload: { state: "interrupted" } });
    env.reply({ event: "segmentUploadState", payload: { state: "uploading", message: "올리는 중" } });
    env.reply({ event: "recordingFinished", payload: { ok: true, saved: true, gapSeconds: 3 } });

    assert.deepEqual(events, [
      "state:interrupted",
      "upload:uploading:올리는 중",
      "done:true:3",
    ]);
  });

  it("forwards startRecording, stopRecording, and syncAccount", async () => {
    const env = installFakeWebKit("https://example.com");
    const bridge = getNativeBridge()!;

    const syncP = bridge.syncAccount();
    env.reply({ id: env.posted[0].id, payload: { ok: true, scoped: true } });
    assert.deepEqual(await syncP, { ok: true, scoped: true, preserved: undefined, error: undefined });

    const startP = bridge.startRecording();
    assert.equal(env.posted[1].action, "startRecording");
    env.reply({ id: env.posted[1].id, payload: { ok: true, backgroundSupported: true } });
    assert.deepEqual(await startP, { ok: true, backgroundSupported: true, recordingKey: undefined, error: undefined });

    const stopP = bridge.stopRecording();
    assert.equal(env.posted[2].action, "stopRecording");
    env.reply({ id: env.posted[2].id, payload: { ok: true, saved: true, partial: false, gapSeconds: 0 } });
    assert.deepEqual(await stopP, { ok: true, saved: true, partial: false, reachedLimit: undefined, gapSeconds: 0, error: undefined });
  });
});
