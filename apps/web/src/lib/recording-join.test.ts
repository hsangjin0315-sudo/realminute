import { test } from "node:test";
import assert from "node:assert/strict";
import { sameProjectRecordings, chooseRecording, recordingJoinChoice } from "./recording-join.ts";
test("join suggestions match project identity and do not merge recordings", async () => {
  const same = { session_id: "demo-active", status: "recording", recording_source: "portal_recording", project: "Shared label", project_id: "opaque-a", project_source: "demo" };
  const other = { ...same, session_id: "demo-other", project_id: "opaque-b" };
  const matches = sameProjectRecordings([same, other], { project: "Shared label", projectId: "opaque-a", projectSource: "demo" });
  assert.deepEqual(matches, [same]);
  assert.deepEqual(sameProjectRecordings([same], { project: "Shared label" }), []);
  const pending = chooseRecording(matches);
  recordingJoinChoice.get().pending!.choose(same.session_id);
  assert.equal(await pending, same.session_id);
  assert.equal(recordingJoinChoice.get().pending, null);
});
