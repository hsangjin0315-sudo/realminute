import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { localNoteBanner } from "./device.ts";

const NOT_CONNECTED = /연결되지 않아/;

describe("the device note banner says why the note is on this device", () => {
  it("never blames the connection while the meeting server is reachable", () => {
    for (const link of ["up", "poll", "connecting"] as const) {
      for (const phase of ["preparing", "recording", "finishing"] as const) {
        for (const sending of [true, false]) {
          const b = localNoteBanner({ link, phase, sending, blocking: null });
          assert.doesNotMatch(b.lines.join(" "), NOT_CONNECTED, `${link}/${phase}/${sending}`);
        }
      }
    }
  });

  it("says the connection is down only when it is", () => {
    for (const link of ["down", "net"] as const) {
      const b = localNoteBanner({ link, phase: "preparing", sending: false, blocking: null });
      assert.match(b.lines[0], /^서버에 연결되지 않아 이 기기에만 적어 둡니다\./);
      assert.equal(b.upload, true);
    }
  });

  it("names the recording that holds the note and why 「+ 새 회의」 waits, with a way to it", () => {
    const b = localNoteBanner({
      link: "up", phase: "finishing", sending: false,
      blocking: { key: "demo-lost", label: "10월 28일 (수) 14:06 · Synthetic weekly sync" },
    });
    const text = b.lines.join(" ");
    assert.match(text, /Synthetic weekly sync/);
    assert.match(text, /새 회의/);
    assert.equal(b.noticeKey, "demo-lost");
    assert.equal(b.upload, false);
  });
});
