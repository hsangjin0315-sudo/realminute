import assert from "node:assert/strict";
import { it } from "node:test";
import { audioErrorText, DEFAULT_UNMUTE_VOLUME, clampVolume, toggleMuteVolume, volumeAfterUnmute } from "./player-core.ts";

it("shows a refused recording as one line, without retry or download", () => {
  assert.deepEqual(audioErrorText(403), { kind: "missing", text: "이 녹음을 들을 권한이 없습니다." });
});

it("restores the previous user volume after mute and unmute", () => {
  for (const volume of [0.25, 0.5, 0.8, 1]) {
    const muted = toggleMuteVolume({ muted: false, volume });
    assert.deepEqual(muted, { muted: true, volume }, `mute at ${volume}`);
    assert.deepEqual(toggleMuteVolume(muted), { muted: false, volume }, `unmute at ${volume}`);
  }
});

it("unmuting from volume 0 restores a safe audible default", () => {
  assert.ok(DEFAULT_UNMUTE_VOLUME > 0 && DEFAULT_UNMUTE_VOLUME <= 1);
  const muted = toggleMuteVolume({ muted: false, volume: 0 });
  assert.deepEqual(muted, { muted: true, volume: 0 });
  assert.deepEqual(toggleMuteVolume(muted), { muted: false, volume: DEFAULT_UNMUTE_VOLUME });
  assert.equal(volumeAfterUnmute(0), DEFAULT_UNMUTE_VOLUME);
});

it("keeps volume inside the audio element range for odd values", () => {
  assert.equal(clampVolume(1.7), 1);
  assert.equal(clampVolume(-0.2), 0);
  assert.equal(clampVolume(Number.NaN), DEFAULT_UNMUTE_VOLUME);
  assert.equal(volumeAfterUnmute(1.7), 1);
  assert.equal(volumeAfterUnmute(-0.2), DEFAULT_UNMUTE_VOLUME);
  assert.equal(volumeAfterUnmute(Number.NaN), DEFAULT_UNMUTE_VOLUME);
});
