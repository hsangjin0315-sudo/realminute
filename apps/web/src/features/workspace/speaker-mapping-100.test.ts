import { it } from "node:test";
import assert from "node:assert/strict";
import {
  cleanSegments,
  distinctSpeakerKeys,
  formatSpeakerMapping,
  parseSpeakerMapping,
  resolveSpeakerLabel,
  speakerCandidates,
  speakerKey,
} from "./transcript.ts";

it("parses spk_N=Name lines and ignores noise", () => {
  assert.deepEqual(parseSpeakerMapping("spk_1=김철수\nspk_2: 이영희\n"), { spk_1: "김철수", spk_2: "이영희" });
  assert.deepEqual(parseSpeakerMapping("spk:0=김철수"), { spk_1: "김철수" });
  assert.deepEqual(
    parseSpeakerMapping("# 설명\n\nspk_1=김철수\n어긋난 줄\nspk_9=\nspk_1=이영희\nspk_2=spk_3\n"),
    { spk_1: "김철수" },
  );
  assert.deepEqual(parseSpeakerMapping(null), {});
  assert.deepEqual(parseSpeakerMapping("spk_0=이름"), {});
});

it("rejects empty, negative, and huge inputs", () => {
  assert.deepEqual(parseSpeakerMapping(""), {});
  assert.deepEqual(parseSpeakerMapping("spk_1=" + "가".repeat(51)), {});
  const huge = Array.from({ length: 500 }, (_, i) => `spk_${i + 1}=이름${i + 1}`).join("\n");
  assert.ok(Object.keys(parseSpeakerMapping(huge)).length <= 64);
  assert.equal(speakerKey(""), "");
  assert.equal(speakerKey("김철수"), "");
  assert.equal(speakerKey("SPK:1"), "spk_2");
});

it("formats back to canonical lines in numeric order", () => {
  assert.equal(formatSpeakerMapping({ spk_2: "이영희", spk_1: "김철수" }), "spk_1=김철수\nspk_2=이영희");
  assert.equal(formatSpeakerMapping({}), "");
});

it("resolves mapped labels to names and leaves the rest alone", () => {
  const names = { spk_1: "김철수" };
  assert.equal(resolveSpeakerLabel("spk_1", names), "김철수");
  assert.equal(resolveSpeakerLabel("spk:0", names), "김철수");
  assert.equal(resolveSpeakerLabel("spk_2", names), "화자 2");
  assert.equal(resolveSpeakerLabel("김철수", names), "김철수");
  assert.equal(resolveSpeakerLabel("spk_1"), "화자 1");
});

it("suggests attendee names from the participants input", () => {
  assert.deepEqual(
    speakerCandidates("새벼리: 김철수 대표, 이영희 대리\n외부: 박서연 팀장\n"),
    ["김철수 대표", "이영희 대리", "박서연 팀장"],
  );
  assert.deepEqual(speakerCandidates(""), []);
  assert.deepEqual(speakerCandidates("줄바꿈 없는 문장"), []);
});

it("collects distinct speaker labels even after names are applied", () => {
  const segs = cleanSegments([
    { speaker: "김철수", speaker_label: "spk_1", start_sec: 0, end_sec: 1, text: "안녕" },
    { speaker: "화자 2", speaker_label: "spk_2", start_sec: 1, end_sec: 2, text: "응" },
    { speaker: "김철수", speaker_label: "spk_1", start_sec: 2, end_sec: 3, text: "또" },
  ]);
  assert.deepEqual(distinctSpeakerKeys(segs), ["spk_1", "spk_2"]);
  assert.deepEqual(distinctSpeakerKeys([]), []);
});
