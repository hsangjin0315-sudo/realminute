import { afterEach, describe, it } from "node:test";
import assert from "node:assert/strict";
import { clockText, closeTrim, openTrim, parseClock, saveTrim, trimStore } from "./trim-store.ts";

const originalFetch = globalThis.fetch;
const sent: Record<string, unknown>[] = [];

function answer(payload: unknown, status = 200) {
  globalThis.fetch = (async (_url: unknown, init?: { body?: string }) => {
    if (init?.body) sent.push(JSON.parse(init.body) as Record<string, unknown>);
    return Response.json(payload, { status });
  }) as typeof fetch;
}

const suggestion = { ok: true, duration_sec: 68, suggested_end_sec: 3.2, message: "합성 제안" };

describe("cutting the end off a recording", () => {
  afterEach(() => {
    globalThis.fetch = originalFetch;
    sent.length = 0;
    closeTrim();
  });

  it("reads and writes times as minutes and seconds", () => {
    assert.equal(parseClock("42:30"), 2550);
    assert.equal(parseClock(" 1:02:03 "), 3723);
    assert.equal(parseClock("75:00"), 4500);
    for (const bad of ["", "90", "1:60", "a:00", "-1:00", "1:2"]) assert.equal(parseClock(bad), null, bad);
    assert.equal(clockText(3.2), "00:03");
    assert.equal(clockText(3723), "01:02:03");
  });

  it("asks for a readable time before sending, then shows the server's refusal", async () => {
    answer(suggestion);
    await openTrim("demo");
    sent.length = 0;
    await saveTrim("soon");
    assert.equal(sent.length, 0);
    answer({ ok: false, error: "확정한 회의는 자를 수 없습니다." }, 409);
    await saveTrim("0:04");
    assert.deepEqual(sent, [{ session_id: "demo", end_sec: 4 }]);
    const { phase } = trimStore.get();
    assert.equal(phase.kind === "ready" && phase.error, "확정한 회의는 자를 수 없습니다.");
  });

  it("drops an answer that arrives after the dialog moved on", async () => {
    answer(suggestion);
    const first = openTrim("demo");
    closeTrim();
    await first;
    assert.deepEqual(trimStore.get(), { sid: null, phase: { kind: "loading" } });
  });
});
