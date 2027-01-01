import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { renderedRowBadge } from "./row-badge.ts";
import { badgeOf, describeSession, withoutBadgeRepeat } from "../../lib/policy.ts";
import type { Session } from "../../types.ts";

function preparing(): Session {
  return { session_id: "s", title: "준비 회의", status: "preparing", status_bucket: "active" };
}

function rowText(s: Session): string {
  const badge = renderedRowBadge(s);
  const describe = withoutBadgeRepeat(badge.text, describeSession(s));
  return `${s.title} ${badge.text} ${describe}`;
}

describe("wording bundle 885: an overridden-badge row states its status once", () => {
  it("dedups against the rendered 준비 중 badge, not the generic badge", () => {
    const s = preparing();
    assert.equal(badgeOf(s).text, "진행 중");
    assert.deepEqual(renderedRowBadge(s), { text: "준비 중", tone: "neutral" });
    assert.equal(describeSession(s), "준비 중");
    assert.equal(withoutBadgeRepeat(renderedRowBadge(s).text, describeSession(s)), "");
  });

  it("shows 준비 중 once across the rendered badge and description", () => {
    const text = rowText(preparing());
    assert.equal(text.split("준비 중").length - 1, 1);
    assert.doesNotMatch(text, /진행 중/);
  });

  it("keeps the completed badge and version-only description", () => {
    const s = {
      session_id: "s",
      title: "완료 회의",
      status: "completed",
      status_bucket: "done",
      review_stage: "review_pending",
      minutes_current_version: 2,
    } as Session;
    assert.deepEqual(renderedRowBadge(s), { text: "작성 완료", tone: "brand" });
    const describe = withoutBadgeRepeat(renderedRowBadge(s).text, describeSession(s));
    assert.equal(describe, "(판본 v2)");
    assert.doesNotMatch(rowText(s).split("(판본 v2)")[0], /작성 완료.*작성 완료/);
  });

  it("states a stalled recording status once and preserves the silence duration", () => {
    const s: Session = {
      session_id: "stalled",
      title: "합성 회의",
      status: "recording",
      status_bucket: "active",
      recording_stalled: true,
      audio_silence_sec: 120,
      paused: false,
      relay_sealed: false,
      relay_behind_parts: 0,
    };
    assert.deepEqual(badgeOf(s), { text: "진행 중", tone: "progress" });
    assert.deepEqual(renderedRowBadge(s), { text: "업로드 끊김", tone: "warn" });
    assert.equal(describeSession(s), "녹음 업로드 끊김 · 2분 0초째");
    assert.equal(
      withoutBadgeRepeat(renderedRowBadge(s).text, describeSession(s)),
      "2분 0초째",
    );
    assert.equal(rowText(s), "합성 회의 업로드 끊김 2분 0초째");
    assert.equal(rowText(s).split("업로드 끊김").length - 1, 1);

    const resumed: Session = { ...s, recording_stalled: false, audio_silence_sec: 0 };
    assert.deepEqual(renderedRowBadge(resumed), { text: "진행 중", tone: "progress" });
    assert.equal(rowText(resumed), "합성 회의 진행 중 녹음 중");
  });

  for (const [seconds, duration] of [
    [undefined, "0초"],
    [null, "0초"],
    [-1, "0초"],
    [0, "0초"],
    [59, "59초"],
    [60, "1분 0초"],
    [3725, "1시간 2분"],
    [3_600_000_000_000, "1000000000시간 0분"],
  ] as const) {
    it(`preserves the silence detail for ${seconds} seconds`, () => {
      const s: Session = {
        session_id: "stalled",
        status: "recording",
        recording_stalled: true,
        audio_silence_sec: seconds,
      };
      assert.equal(
        withoutBadgeRepeat(renderedRowBadge(s).text, describeSession(s)),
        `${duration}째`,
      );
      assert.equal(rowText(s).split("업로드 끊김").length - 1, 1);
    });
  }

  it("keeps pause, seal and relay-backlog details on a stalled row", () => {
    const stalled: Session = { session_id: "stalled", status: "recording", recording_stalled: true };
    const cases: Array<[Partial<Session>, string]> = [
      [{ paused: true }, "일시정지 중"],
      [{ relay_sealed: true, relay_behind_parts: 30 }, "마치는 중 · 서버로 옮기는 중 (약 1분 분량 남음)"],
      [{ relay_behind_parts: 60 }, "녹음 중 · 서버로 옮기는 중 (약 1분 분량 밀림)"],
    ];
    for (const [fields, expected] of cases) {
      const s: Session = { ...stalled, ...fields };
      assert.equal(withoutBadgeRepeat(renderedRowBadge(s).text, describeSession(s)), expected);
    }
    assert.equal(
      withoutBadgeRepeat("업로드 끊김", "녹음 장치 업로드 끊김 · 장치를 확인하세요"),
      "녹음 장치 업로드 끊김 · 장치를 확인하세요",
    );
  });
});
