import { describe, it } from "node:test";
import assert from "node:assert/strict";
import type { Session } from "../../types.ts";
import { dropoutText, gapCheckText, isMemoOnly, isSilentAudio, micCauseText } from "./audio-check.ts";

const s = (audio_check: Session["audio_check"]) => ({ session_id: "x", audio_check }) as Session;

describe("audio check display", () => {
  it("flags a fully silent recording and no dropout line", () => {
    assert.equal(isSilentAudio(s({ silent: true, peak_db: -91, spans: [] })), true);
    assert.equal(dropoutText(s({ silent: true, spans: [[0, null]] })), "");
  });

  it("lists dropouts in minutes", () => {
    assert.equal(isSilentAudio(s({ silent: false, spans: [[725, 910], [3000, null]] })), false);
    assert.equal(dropoutText(s({ silent: false, spans: [[725, 910], [3000, null]] })), "12~16분, 50분부터 끝까지");
  });

  it("shows nothing for unchecked or normal recordings", () => {
    assert.equal(isSilentAudio(s(undefined)), false);
    assert.equal(dropoutText(s({ silent: false, spans: [] })), "");
  });
});

describe("mic cause", () => {
  it("names the device, the first warning and other microphones", () => {
    const x = { session_id: "x", mic_info: { label: "Microphone (Realtek)", device_count: 3 },
                mic_events: [{ sec: 5, kind: "zero" }, { sec: 30, kind: "sound" }] } as Session;
    assert.equal(micCauseText(x),
      "녹음 장치: Microphone (Realtek). 녹음 5초 무렵 마이크에서 소리가 0으로 들어왔습니다(음소거 키·입력 볼륨·마이크 스위치). 이 PC에는 다른 마이크가 2개 더 있었습니다.");
    assert.equal(micCauseText({ session_id: "y" } as Session), "");
  });

  it("explains recorder restart, device sleep and lost microphone", () => {
    const at = (kind: string) => micCauseText({ session_id: "z", mic_events: [{ sec: 75, kind }] } as Session);
    assert.equal(at("restarted"), "녹음 1분 15초 무렵 마이크가 끊겼다가 다시 연결됐습니다(끊긴 동안은 녹음되지 않음).");
    assert.equal(at("suspended"), "녹음 1분 15초 무렵 녹음 기기가 잠들어 그동안 녹음되지 않았습니다.");
    assert.equal(at("lost"), "녹음 1분 15초 무렵 마이크를 다시 연결하지 못해 녹음이 멈췄습니다.");
  });
});

describe("memo only", () => {
  it("reads the memo-only receipt", () => {
    assert.equal(isMemoOnly({ session_id: "x", last_transcript_receipt: { mode: "memo_only" } } as Session), true);
    assert.equal(isMemoOnly({ session_id: "x", last_transcript_receipt: { mode: "live" } } as Session), false);
  });
});

describe("gap check after the meeting (#554)", () => {
  const at = (audio_check: Session["audio_check"], mic_events: Session["mic_events"] = []) =>
    ({ audio_check, mic_events }) as unknown as Session;
  it("says nothing until the server has measured the received audio", () => {
    assert.equal(gapCheckText(at(null)), "");
    assert.equal(gapCheckText(at({ silent: false, spans: [] }, [{ sec: 600, kind: "gapcheck", gap_sec: 40 }])), "",
      "a device estimate from an older build is not the verdict");
  });
  it("reports no gap within start and stop alignment error", () => {
    assert.equal(gapCheckText(at({ received_sec: 595, gap_sec: 5 })), "녹음 공백 없음");
  });
  it("prints the server-measured seconds and the screen-off moments the device noted", () => {
    assert.equal(
      gapCheckText(at({ received_sec: 9209.6, gap_sec: 31 }, [{ sec: 720, kind: "hidden", gap_sec: 45 }, { sec: 800, kind: "zero" }])),
      "녹음 중 약 31초가 녹음되지 않았습니다 · 화면이 꺼졌던 때: 12분 무렵 45초",
    );
  });
});
