import { afterEach, describe, it } from "node:test";
import assert from "node:assert/strict";
import { errMsg } from "../../lib/api.ts";
import {
  attendeeDirectoryFailure, loadAttendeeDirectory, loadRecentCombinations,
  recentCombinationsFailure,
} from "./attendee-picker.ts";

const savedFetch = globalThis.fetch;

function failWith(error: string) {
  globalThis.fetch = (async () => Response.json({ ok: false, error }, { status: 503 })) as typeof fetch;
}

describe("attendee and recent-combination failures name the server reason", () => {
  afterEach(() => {
    globalThis.fetch = savedFetch;
  });

  it("a directory outage lands in the directory notice", async () => {
    failWith("synthetic directory outage");
    const err = await loadAttendeeDirectory(new AbortController().signal).then(
      () => null,
      (caught: unknown) => caught,
    );
    assert.ok(err, "the directory loader must reject while the directory is down");
    assert.equal(errMsg(err), "synthetic directory outage");
    const notice = attendeeDirectoryFailure(err);
    assert.match(notice, /조직도를 불러오지 못했습니다/);
    assert.match(notice, /synthetic directory outage/);
  });

  it("a session-list outage lands in the recent-combination notice", async () => {
    failWith("synthetic session outage");
    const err = await loadRecentCombinations(
      { organization: "ExampleOrg", people: [] }, null, new AbortController().signal,
    ).then(
      () => null,
      (caught: unknown) => caught,
    );
    assert.ok(err, "the recent loader must reject while the session list is down");
    assert.equal(errMsg(err), "synthetic session outage");
    const notice = recentCombinationsFailure(err);
    assert.match(notice, /최근 조합을 불러오지 못했습니다/);
    assert.match(notice, /synthetic session outage/);
  });

  it("a bodyless rejection still leaves a notice instead of staying silent", async () => {
    globalThis.fetch = (async () => new Response("", { status: 503 })) as typeof fetch;
    const directoryErr = await loadAttendeeDirectory(new AbortController().signal).then(
      () => null,
      (caught: unknown) => caught,
    );
    assert.ok(directoryErr, "the directory loader must reject on a bodyless 503");
    assert.ok(attendeeDirectoryFailure(directoryErr), "directory failure leaves a notice");
    const recentErr = await loadRecentCombinations(
      { organization: "ExampleOrg", people: [] }, null, new AbortController().signal,
    ).then(
      () => null,
      (caught: unknown) => caught,
    );
    assert.ok(recentErr, "the recent loader must reject on a bodyless 503");
    assert.ok(recentCombinationsFailure(recentErr), "recent failure leaves a notice");
  });
});
