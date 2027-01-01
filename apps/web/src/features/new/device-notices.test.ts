import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { discardConfirmText, meetingLabel, minutesHandoff, noticeFor, noticeView, type DeviceNotice, type NoticeState } from "./device-notices.ts";

const notice = (state: NoticeState, patch: Partial<DeviceNotice> = {}): DeviceNotice => ({
  key: "example-key", what: "녹음", wholeAudio: null, state,
  meeting: { label: "10월 28일 (수) 14:06 · Synthetic weekly sync", sid: "20261028_140600_example" }, ...patch,
});

describe("a recording waiting for the server", () => {
  it("promises minutes only when the server will write them", () => {
    assert.match(noticeView(notice({ kind: "cloud-wait", minutes: true })).body, /회의록을 만듭니다/);
    assert.doesNotMatch(noticeView(notice({ kind: "cloud-wait", minutes: false })).body, /회의록/);
  });
  it("shows handoff only for the server-assigned meeting whose sealed recording requested minutes", () => {
    const sid = "selected-synthetic-meeting";
    const meeting = { label: "Synthetic meeting", sid };
    const sealed = notice({ kind: "cloud-wait", minutes: true }, { meeting });
    assert.equal(minutesHandoff({ sealed }, sid), sealed);
    assert.equal(minutesHandoff({ sealed }, "other-meeting"), undefined);
    assert.equal(minutesHandoff({ sealed }, null), undefined);
    for (const other of [
      notice({ kind: "cloud-wait", minutes: true }, { what: "파일", meeting }),
      notice({ kind: "cloud-wait", minutes: false }, { meeting }),
      notice({ kind: "cloud-refused", reason: "synthetic" }, { meeting }),
    ]) assert.equal(minutesHandoff({ other }, sid), undefined);
  });
  it("finds the notice of the recording that owns the pending count", () => {
    const items = { "example-key": notice({ kind: "cloud-wait", minutes: true }) };
    assert.equal(noticeFor(items, "example-key"), true);
    assert.equal(noticeFor(items, "20261028_140600_example"), true);
    assert.equal(noticeFor(items, "another-recording"), false);
    assert.equal(noticeFor(items, null), false);
  });
});

describe("meetingLabel names the meeting a person would recognise", () => {
  it("uses the start time in the meeting's zone and the title", () => {
    assert.match(meetingLabel({ title: "Synthetic sync", startedAt: "2026-10-28T05:06:00Z", meetingDate: "2026-10-28", timeZone: "Asia/Seoul" }),
      /10월 28일 \(수\) 14:06 · Synthetic sync$/);
  });
  it("reads the time from the server meeting id when nothing else is known", () => {
    assert.match(meetingLabel({ sid: "20261028_140605_example" }), /10월 28일 \(수\) 14:06 · 제목 없는 회의$/);
  });
  it("names a file by its name", () => {
    assert.equal(meetingLabel({ fileName: "example.m4a", title: "ignored" }), "파일 「example.m4a」");
  });
});

describe("noticeView: every state says what it means and how to resolve it", () => {
  it("keeps the session number for the operator when the server keeps refusing", () => {
    const v = noticeView(notice({ kind: "stuck", minutes: 7, status: 503 }));
    assert.match(v.body, /7분째/);
    assert.match(v.detail ?? "", /20261028_140600_example/);
    assert.match(v.detail ?? "", /503/);
  });
  it("a refused or failed recording that stays on this device can be retried or cleared", () => {
    assert.deepEqual(noticeView(notice({ kind: "cloud-refused", reason: "Example refusal" }, { wholeAudio: "chunks" })).actions,
      ["retry", "save", "open", "discard"]);
    assert.deepEqual(noticeView(notice({ kind: "failed", reason: "Example", kept: true })).actions, ["retry", "open", "discard"]);
    assert.deepEqual(noticeView(notice({ kind: "failed", reason: "Example", kept: false })).actions, ["open"]);
  });
  it("whenever the recording's audio is still on this device, the person can save it or knowingly delete it", () => {
    const held: NoticeState[] = [
      { kind: "gone" },
      { kind: "halted", text: "Example refused piece", tone: "danger", kept: true },
      { kind: "halted", text: "Example short recording", tone: "warn", kept: true },
      { kind: "failed", reason: "Example", kept: true },
      { kind: "stop-unconfirmed" },
      { kind: "cloud-refused", reason: "Example refusal" },
      { kind: "cloud-lost", server: "offline" },
      { kind: "cloud-lost", server: "no-answer" },
      { kind: "cloud-lost", server: "login" },
      { kind: "cloud-lost", server: "server-busy" },
      { kind: "cloud-lost", server: "undecidable" },
      { kind: "cloud-lost", server: "absent" },
      { kind: "cloud-lost", server: "ambiguous" },
      { kind: "cloud-lost", server: { match: "session", sid: "s", title: "t", hasEveryPiece: false } },
      { kind: "cloud-lost", server: { match: "session", sid: "s", title: "t", hasEveryPiece: true } },
      { kind: "cloud-lost", server: { match: "candidate", sid: "s", title: "t" } },
      { kind: "cancelled-lost" },
    ];
    for (const state of held) {
      const v = noticeView(notice(state, { wholeAudio: "chunks" }));
      assert.ok(v.actions.includes("save") && v.actions.includes("discard"), `${state.kind} ${JSON.stringify(state)}: ${v.actions}`);
      assert.equal(v.needsPerson, true, state.kind);
    }
    assert.ok(noticeView(notice({ kind: "halted", text: "Example", tone: "danger", kept: true }, { wholeAudio: "chunks" })).actions.includes("retry"));
    assert.deepEqual(noticeView(notice({ kind: "halted", text: "Example", tone: "danger", kept: false }, { wholeAudio: "chunks" })).actions, ["open"]);
  });
  it("a recording waiting a long time to be sent can be saved as a file", () => {
    for (const state of [{ kind: "offline" }, { kind: "login" }, { kind: "stuck", minutes: 7, status: 503 }, { kind: "cloud-wait", minutes: true }] as NoticeState[]) {
      assert.ok(noticeView(notice(state, { wholeAudio: "chunks" })).actions.includes("save"), state.kind);
    }
  });
  it("a lost file upload does not promise a check this device cannot make", () => {
    const v = noticeView(notice({ kind: "cloud-lost", server: "undecidable" }, { wholeAudio: "file", what: "파일" }));
    assert.deepEqual(v.actions, ["save", "discard"]);
    assert.doesNotMatch(v.body, /다시 확인/);
  });
  it("progress never asks the person for anything", () => {
    for (const state of [{ kind: "sending" }, { kind: "offline" }, { kind: "cloud-wait", minutes: true }, { kind: "done", text: "Example done" }] as NoticeState[]) {
      assert.equal(noticeView(notice(state)).needsPerson, false, state.kind);
    }
  });
  it("the delete confirm names the meeting, and says the server meeting stays when one was found", () => {
    const found = discardConfirmText(notice({ kind: "cloud-lost", server: { match: "session", sid: "s", title: "t", hasEveryPiece: true } }));
    assert.match(found, /Synthetic weekly sync/);
    assert.match(found, /그대로 둡니다/);
    assert.match(found, /되돌릴 수 없습니다/);
    assert.doesNotMatch(discardConfirmText(notice({ kind: "cloud-lost", server: { match: "session", sid: "s", title: "t", hasEveryPiece: false } })), /그대로 둡니다/);
    const candidate = { kind: "cloud-lost", server: { match: "candidate", sid: "s", title: "t" } } as const;
    assert.match(discardConfirmText(notice(candidate)), /이 기기에만 있을 수 있습니다.*되돌릴 수 없습니다/);
    assert.match(discardConfirmText(notice({ kind: "cancelled-lost" }, { what: "취소한 녹음" })), /되돌릴 수 없습니다/);
    assert.match(discardConfirmText(notice({ kind: "cloud-lost", server: "absent" })), /되돌릴 수 없습니다/);
    assert.match(discardConfirmText(notice({ kind: "cloud-lost", server: "absent" }, { what: "취소한 녹음" })), /^취소한 녹음/);
  });
});
