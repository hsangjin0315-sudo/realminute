import { it } from "node:test";
import assert from "node:assert/strict";
import { audioFileError, audioMime, validMeetingDate } from "./audio-file.ts";
import { audioStepIndex } from "../../lib/policy.ts";

it("validates audio before selection without trusting the MIME reported by a browser", () => {
  const limit = 90 * 1024 * 1024;
  assert.equal(audioMime("example.M4A"), "audio/mp4");
  assert.equal(audioFileError({ name: "example.wav", size: limit }, limit), null);
  assert.ok(audioFileError({ name: "example.wav", size: limit + 1 }, limit));
  assert.ok(audioFileError({ name: "example.mp3", size: 0 }, limit));
  assert.ok(audioFileError({ name: "example.pdf", size: 12 }, limit));
  assert.equal(audioMime("example.constructor"), undefined);
  assert.equal(audioMime("example.__proto__"), undefined);
});

it("rejects empty, malformed, and impossible meeting dates before an upload", () => {
  assert.equal(validMeetingDate("2024-02-29"), true);
  for (const value of ["", "0000-01-01", "2026-02-29", "2026-04-31", "2026-13-01", "2026-1-2"]) {
    assert.equal(validMeetingDate(value), false, value);
  }
});

it("distinguishes saved audio, waiting transcription, and a result needing attention", () => {
  assert.equal(audioStepIndex("uploading"), 0);
  assert.equal(audioStepIndex("queued"), 1);
  assert.equal(audioStepIndex("running"), 1);
  assert.equal(audioStepIndex("awaiting_answer"), 2);
  assert.equal(audioStepIndex("validation_failed"), 2);
  assert.equal(audioStepIndex("review_pending"), 3);
  assert.equal(audioStepIndex("failed"), -1);
  assert.equal(audioStepIndex("cancelled"), -1);
});
