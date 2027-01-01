import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { keyboardInset, keyboardOpen, shortSaveText, splitWarning, statusBarModel } from "./note-view.ts";
import { CHUNK_STALL_TEXT, RECOVER_TEXT, RESTORED_TEXT, LOST_GONE_TEXT, WAKE_UNSUPPORTED_TEXT } from "./flow.ts";

const base = { isRecording: true, stateText: "녹음 중", micText: "", recNotice: "" };

describe("keyboard inset", () => {
  it("lifts the dock by the hidden height and never goes negative", () => {
    assert.equal(keyboardInset(844, { height: 544, offsetTop: 0 }), 300);
    assert.equal(keyboardInset(844, { height: 844, offsetTop: 0 }), 0);
    assert.equal(keyboardInset(844, { height: 900, offsetTop: 0 }), 0);
    assert.equal(keyboardInset(844, null), 0);
  });
});

describe("status bar model", () => {
  it("is calm and says saved while recording normally", () => {
    const m = statusBarModel(base);
    assert.equal(m.tone, "ok");
    assert.deepEqual(m.messages, []);
    assert.deepEqual(m.save, { text: "녹음이 저장되고 있습니다", tone: "ok" });
  });
  it("turns warn on stall and recovery, and says the sound is not being saved", () => {
    for (const text of [CHUNK_STALL_TEXT, RECOVER_TEXT]) {
      const m = statusBarModel({ ...base, stateText: text });
      assert.equal(m.tone, "warn");
      assert.equal(m.messages[0].text, text);
      assert.equal(m.save.tone, "warn");
    }
  });
  it("shows the mic warning as danger but not while recovery already speaks", () => {
    assert.equal(statusBarModel({ ...base, micText: "마이크가 막혀 있습니다." }).tone, "danger");
    const m = statusBarModel({ ...base, stateText: RECOVER_TEXT, micText: "마이크 연결이 끊겼습니다." });
    assert.deepEqual(m.messages.map((x) => x.key), ["recover"]);
  });
  it("keeps the reconnect notice as information and a lost notice as danger", () => {
    const ok = statusBarModel({ ...base, recNotice: RESTORED_TEXT });
    assert.equal(ok.tone, "ok");
    assert.equal(ok.messages[0].tone, "info");
    const lost = statusBarModel({ ...base, isRecording: false, stateText: "x", recNotice: LOST_GONE_TEXT });
    assert.equal(lost.tone, "danger");
  });
  it("warns when the screen wake lock is unavailable while recording", () => {
    const m = statusBarModel({ ...base, wakeUnsupported: true });
    assert.equal(m.tone, "warn");
    assert.ok(m.messages.some((x) => x.key === "wake" && x.text === WAKE_UNSUPPORTED_TEXT));
    assert.equal(statusBarModel({ ...base, wakeUnsupported: false }).tone, "ok");
    assert.equal(statusBarModel({ ...base, wakeUnsupported: true, isRecording: false }).tone, "ok");
  });
  it("reports offline collection and earlier recordings still sending in the save slot", () => {
    const off = statusBarModel({ ...base, stateText: "녹음 중 · 연결이 끊겨 이 기기에 모아 두고 있습니다. 연결되면 자동으로 보냅니다." });
    assert.equal(off.save.text, "연결이 끊겨 녹음을 이 기기에 모아 두고 있습니다");
    assert.equal(off.tone, "warn");
    const login = statusBarModel({ ...base, stateText: "녹음 중 · 로그인이 풀렸습니다. 다시 로그인하면 이어서 보냅니다." });
    assert.equal(login.messages[0].text, "로그인이 풀렸습니다. 다시 로그인하면 이어서 보냅니다.");
    const back = statusBarModel({ ...base, sendingBehind: true });
    assert.deepEqual(back.save, { text: "이전 녹음을 보내고 있습니다", tone: "progress" });
    assert.equal(back.tone, "ok");
  });
});

describe("warning split", () => {
  it("keeps the first sentence and moves the rest behind details", () => {
    const t = "「마이크」가 막혀 있습니다. 윈도우 설정을 확인하세요. 이대로면 소리 없는 녹음이 됩니다.";
    assert.deepEqual(splitWarning(t), { head: "「마이크」가 막혀 있습니다.", rest: "윈도우 설정을 확인하세요. 이대로면 소리 없는 녹음이 됩니다." });
  });
  it("does not split texts without a sentence break or with nothing after it", () => {
    for (const t of ["마이크가 끊겨 다시 연결하는 중입니다 · 이 동안은 녹음되지 않습니다", "끝났습니다. "]) {
      assert.equal(splitWarning(t).rest, "");
      assert.equal(splitWarning(t).head, t);
    }
  });
});

describe("keyboard open and short save text", () => {
  const base = { textFocused: true, visibleHeight: 480, screenHeight: 844, phone: true };
  it("is open only on a phone with a focused text field and a much shorter visible height", () => {
    assert.equal(keyboardOpen(base), true);
    assert.equal(keyboardOpen({ ...base, textFocused: false }), false);
    assert.equal(keyboardOpen({ ...base, phone: false }), false);
    assert.equal(keyboardOpen({ ...base, visibleHeight: 760 }), false);
  });
  it("maps the save tone to one short word", () => {
    assert.equal(shortSaveText("ok"), "저장됨");
    assert.equal(shortSaveText("progress"), "보내는 중");
  });
});


describe("shared sound that stopped arriving", () => {
  const silent = { kind: "silent" as const, minutes: 3 };
  it("is a danger line in the dock that names how long", () => {
    const m = statusBarModel({ ...base, systemAudioFeedback: silent });
    assert.equal(m.tone, "danger");
    assert.match(m.messages[0].text, /공유한 소리가 3분째 들어오지 않습니다/);
  });
  it("is not shown while recording is paused", () => {
    assert.deepEqual(statusBarModel({ ...base, systemAudioFeedback: silent, paused: true }).messages, []);
  });
});
