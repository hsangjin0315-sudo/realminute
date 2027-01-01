import assert from "node:assert/strict";
import { afterEach, describe, it } from "node:test";
import { NativeBridge, resetNativeBridgeForTest } from "../../lib/native-bridge.ts";
import {
  bumpLocalRecordingsEpoch, loadLocalRecordings, localRecordingsStore,
  localRecordingActions, localRecordingText, normalizeLocalRows, type LocalRecordingRow,
} from "./local-recordings.ts";

const KEY_A = "a".repeat(32);
const KEY_B = "b".repeat(32);

const row = (overrides: Partial<LocalRecordingRow> = {}): LocalRecordingRow => ({
  key: KEY_A,
  date: "2026-12-30",
  bytes: 64000,
  status: "ready",
  sent: false,
  partial: false,
  ...overrides,
});

function fakeBridge(rows: unknown[]): NativeBridge {
  return {
    knows(feature: string) { return feature === "recordingUploadQueue"; },
    async listRecordings() { return normalizeLocalRows(rows); },
  } as unknown as NativeBridge;
}

afterEach(() => {
  bumpLocalRecordingsEpoch();
  resetNativeBridgeForTest();
});

describe("local recordings on the meeting screen", () => {
  it("describes each upload state in plain Korean with the next action", () => {
    assert.match(localRecordingText(row({ status: "ready" })).detail, /보낼 준비/);
    assert.match(localRecordingText(row({ status: "uploading" })).detail, /올리는 중/);
    assert.match(localRecordingText(row({ status: "retrying" })).detail, /다시 시도/);
    assert.match(localRecordingText(row({ status: "blocked", blockedReason: "device-account" })).detail, /계정/);
    assert.match(localRecordingText(row({ status: "sent", sent: true, sessionId: "회의.1" })).detail, /회의록/);
  });

  it("offers retry and delete for unsent audio and minutes only after upload", () => {
    assert.deepEqual(localRecordingActions(row({ status: "retrying" })), {
      retry: true, openSid: null, remove: true,
    });
    assert.deepEqual(localRecordingActions(row({ status: "sent", sent: true, sessionId: "회의.1" })), {
      retry: false, openSid: "회의.1", remove: true,
    });
    assert.deepEqual(localRecordingActions(row({ key: KEY_B, status: "blocked", blockedReason: "device-account" })), {
      retry: true, openSid: null, remove: true,
    });
  });

  it("drops rows when the account changes or the session expires", async () => {
    await loadLocalRecordings(fakeBridge([row({ status: "sent", sent: true, sessionId: "회의.1" })]));
    assert.equal(localRecordingsStore.get().rows.length, 1);
    const before = localRecordingsStore.get().generation;
    bumpLocalRecordingsEpoch();
    assert.equal(localRecordingsStore.get().rows.length, 0);
    assert.equal(localRecordingsStore.get().generation, before + 1);
    let staleOverride = false;
    const stale = fakeBridge([row()]);
    stale.listRecordings = async () => {
      staleOverride = true;
      bumpLocalRecordingsEpoch();
      return [row()];
    };
    await loadLocalRecordings(stale);
    assert.equal(staleOverride, true);
    assert.equal(localRecordingsStore.get().rows.length, 0, "stale rows must not repopulate after logout");
  });

  it("ignores malformed keys in native replies", () => {
    const rows = normalizeLocalRows([
      { key: KEY_A, date: "2026-12-30", bytes: 10, status: "ready", sent: false, partial: false },
      { key: "not-a-hex-key", date: "2026-12-30", bytes: 10, status: "sent", sent: true, partial: false, sessionId: "회의.1" },
    ]);
    assert.equal(rows.length, 1);
    assert.equal(rows[0].key, KEY_A);
  });
});
