import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { dockStatusLineShown } from "./note-view.ts";

describe("dock status line shows the preparing state once (#1503)", () => {
  it("hides the float line while starting; the centered line already says it", () => {
    assert.equal(dockStatusLineShown({
      isRecording: false, isStarting: true, stateText: "녹음 준비 중…",
      ring: "spin", tone: null, idleHint: false,
    }), false);
  });

  it("keeps the float line for other progress states", () => {
    assert.equal(dockStatusLineShown({
      isRecording: false, isStarting: false, stateText: "서버가 파일을 받았습니다. 회의록을 만드는 중입니다.",
      ring: "spin", tone: null, idleHint: false,
    }), true);
  });

  it("keeps the idle-hint, recording and fault rules", () => {
    assert.equal(dockStatusLineShown({
      isRecording: false, isStarting: false, stateText: "녹음을 시작하거나 녹음 파일을 선택하세요.",
      ring: null, tone: null, idleHint: true,
    }), false);
    assert.equal(dockStatusLineShown({
      isRecording: false, isStarting: false, stateText: "녹음을 시작하거나 녹음 파일을 선택하세요.",
      ring: "spin", tone: null, idleHint: true,
    }), true);
    assert.equal(dockStatusLineShown({
      isRecording: true, isStarting: false, stateText: "녹음 중",
      ring: null, tone: null, idleHint: false,
    }), false);
    assert.equal(dockStatusLineShown({
      isRecording: false, isStarting: false, stateText: "오디오 문제",
      ring: null, tone: null, audioFaultMessage: "오디오 문제", idleHint: false,
    }), false);
  });
});
