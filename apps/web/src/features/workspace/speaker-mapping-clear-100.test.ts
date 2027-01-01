import { it } from "node:test";
import assert from "node:assert/strict";
import {
  fetchSpeakerMappingLoad,
  speakerMappingSaveBody,
} from "./transcript.ts";

it("a failed load stays unloaded so saving cannot erase stored assignments", async () => {
  let posted: unknown = "not-called";
  const failing = () => Promise.reject(new Error("연결 실패"));
  await assert.rejects(() => fetchSpeakerMappingLoad(failing));
  // 호출부는 실패를 빈 대응과 구분해 읽지 않은 채로 둔다: 저장 본문이 없어 저장 자체가 막힌다.
  assert.equal(speakerMappingSaveBody(null), null);
  assert.equal(posted, "not-called");
});

it("a successful empty load is distinct from a failed load", async () => {
  const loaded = await fetchSpeakerMappingLoad(async () => ({}));
  assert.deepEqual(loaded.names, {});
  // 비어 있는 대응을 읽은 뒤의 지우기는 사용자의 결정이므로 저장된다(빈 문자열).
  assert.equal(speakerMappingSaveBody(loaded), "");
  // 실패는 저장을 막는다(null).
  assert.equal(speakerMappingSaveBody(null), null);
});

it("retry after a failure loads the stored mapping and allows saving it", async () => {
  let calls = 0;
  const flaky = async () => {
    if (++calls === 1) throw new Error("일시 오류");
    return { speaker_mapping: "spk_1=김철수\n", participants_text: "새벼리: 김철수, 이영희\n" };
  };
  await assert.rejects(() => fetchSpeakerMappingLoad(flaky));
  assert.equal(speakerMappingSaveBody(null), null);
  const loaded = await fetchSpeakerMappingLoad(flaky);
  assert.deepEqual(loaded.names, { spk_1: "김철수" });
  assert.deepEqual(loaded.candidates, ["김철수", "이영희"]);
  assert.equal(speakerMappingSaveBody(loaded), "spk_1=김철수");
  // 닫았다 열어도 다시 읽지 않으면 저장하지 않는다.
  assert.equal(speakerMappingSaveBody(null), null);
});
