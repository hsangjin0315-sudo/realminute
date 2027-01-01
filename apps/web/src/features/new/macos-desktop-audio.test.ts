import assert from "node:assert/strict";
import { afterEach, beforeEach, describe, it } from "node:test";
import { openSystemAudio, setPickedInput, systemAudioAvailable, SystemAudioShareError } from "./mic.ts";

class Track {
  readyState = "live";
  stop() { this.readyState = "ended"; }
}

class DisplayStream {
  readonly video = new Track();
  readonly audio = new Track();
  private videos = [this.video];
  private readonly withAudio: boolean;
  constructor(withAudio = true) { this.withAudio = withAudio; }
  getVideoTracks() { return [...this.videos]; }
  getAudioTracks() { return this.withAudio ? [this.audio] : []; }
  getTracks() { return [...this.getVideoTracks(), ...this.getAudioTracks()]; }
  removeTrack(track: Track) { this.videos = this.videos.filter((video) => video !== track); }
}

const keys = ["window", "navigator", "localStorage"] as const;
const descriptors = Object.getOwnPropertyDescriptors(globalThis);

describe("macOS desktop system audio", () => {
  let capture: DisplayStream;
  let release: (() => void) | undefined;
  let displayError: Error | null;

  function desktop(systemAudio?: { supported: boolean; mac: boolean }) {
    Object.defineProperty(globalThis, "window", {
      configurable: true,
      value: {
        realminuteDesktop: {
          systemAudio,
          onReleaseCapture(cb: () => void) { release = cb; }
        }
      }
    });
  }

  beforeEach(() => {
    capture = new DisplayStream();
    displayError = null;
    release = undefined;
    const storage = new Map<string, string>();
    Object.defineProperty(globalThis, "localStorage", {
      configurable: true,
      value: {
        getItem: (k: string) => storage.get(k) ?? null,
        setItem: (k: string, val: string) => storage.set(k, val),
        removeItem: (k: string) => storage.delete(k)
      }
    });
    Object.defineProperty(globalThis, "navigator", {
      configurable: true,
      value: {
        mediaDevices: {
          getDisplayMedia: async () => {
            if (displayError) throw displayError;
            return capture;
          }
        }
      }
    });
    setPickedInput({ kind: "system" });
  });

  afterEach(() => {
    for (const key of keys) {
      const descriptor = descriptors[key];
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else Reflect.deleteProperty(globalThis, key);
    }
  });

  it("tells an unsupported Mac to use the microphone alone", async () => {
    desktop({ supported: false, mac: true });
    assert.equal(systemAudioAvailable(), false);
    await assert.rejects(openSystemAudio(), (error: unknown) => {
      assert.match((error as Error).message, /macOS 14\.2/);
      assert.match((error as Error).message, /마이크/);
      return true;
    });
  });

  it("explains the macOS system audio setting when permission is denied", async () => {
    desktop({ supported: true, mac: true });
    capture = new DisplayStream(false);
    await assert.rejects(openSystemAudio(), (error: unknown) => {
      assert.ok(error instanceof SystemAudioShareError);
      assert.equal(error.reason, "no-audio");
      assert.match(error.message, /시스템 설정/);
      assert.match(error.message, /마이크/);
      return true;
    });
    assert.equal(capture.video.readyState, "ended");
  });

  it("offers the macOS permission setting after the consent dialog is cancelled", async () => {
    desktop({ supported: true, mac: true });
    displayError = Object.assign(new Error("denied"), { name: "NotAllowedError" });
    await assert.rejects(openSystemAudio(), (error: unknown) => {
      assert.match((error as Error).message, /시스템 설정/);
      assert.match((error as Error).message, /마이크/);
      return true;
    });
  });

  it("stops an active capture when the desktop app releases it", async () => {
    desktop({ supported: true, mac: true });
    const stream = await openSystemAudio();
    assert.equal(stream.getAudioTracks()[0]?.readyState, "live");
    release?.();
    assert.equal(capture.audio.readyState, "ended");
  });

  it("drops late audio and video after release without stopping the next consented stream", async () => {
    desktop({ supported: true, mac: true });
    const late = capture;
    const opening = openSystemAudio();
    release?.();
    capture = new DisplayStream();
    const next = await openSystemAudio();
    await assert.rejects(opening);
    assert.deepEqual([late.audio.readyState, late.video.readyState], ["ended", "ended"]);
    assert.equal(next.getAudioTracks()[0].readyState, "live");
    release?.();
    assert.equal(capture.audio.readyState, "ended");
  });

  it("does not claim an OS denial when the user cancels sharing", async () => {
    desktop({ supported: true, mac: true });
    displayError = new DOMException("", "NotAllowedError");
    await assert.rejects(openSystemAudio(), (error: Error) => {
      assert.match(error.message, /취소/);
      assert.doesNotMatch(error.message, /권한이 허용되지 않았습니다/);
      return true;
    });
  });

  it("keeps the browser wording when no desktop capability is exposed", async () => {
    desktop(undefined);
    assert.equal(systemAudioAvailable(), true);
    capture = new DisplayStream(false);
    await assert.rejects(openSystemAudio(), (error: unknown) => {
      assert.match((error as Error).message, /회의 탭의 오디오 공유/);
      return true;
    });
  });
});
