import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { flowStore, recStopDisplayLabel } from "../new/flow-store.ts";
import {
  BACKEND_STOP_RETAIN_TEXT,
  REC_STOP_FIXUP_LABEL,
  RECORDING_UPLOAD_TITLE,
  setRecStopFixup,
} from "../new/flow.ts";
import { JOIN_REASONS } from "../../lib/recording-join.ts";

const initialStopLabel = flowStore.get().recStopLabel;

describe("wording bundle 885: ending a recording says 마치기", () => {
  it("keeps the stop-button label, its default, and its dock mapping on one word", () => {
    assert.equal(initialStopLabel, "마치기");
    setRecStopFixup(false);
    assert.equal(flowStore.get().recStopLabel, "마치기");
    assert.equal(recStopDisplayLabel("마치기"), "녹음 마치기");
    assert.equal(recStopDisplayLabel("마치기 다시 확인"), "마치기 다시 확인");
  });

  it("asks to finish with 보내기, never 올리기, 업로드 or 종료", () => {
    assert.equal(
      RECORDING_UPLOAD_TITLE,
      "녹음 중에는 파일을 보낼 수 없습니다. 먼저 녹음을 마치세요.",
    );
    assert.doesNotMatch(RECORDING_UPLOAD_TITLE, /올릴|업로드|종료/);
  });

  it("replaces the 마침 noun with what people actually hear", () => {
    assert.equal(REC_STOP_FIXUP_LABEL, "마치기 다시 확인");
    assert.equal(
      BACKEND_STOP_RETAIN_TEXT,
      "서버에서 녹음을 마쳤다는 신호를 아직 확인하지 못했습니다. 음성과 참고 파일은 보관했습니다. 잠시 후 다시 확인하세요.",
    );
    setRecStopFixup(true, REC_STOP_FIXUP_LABEL);
    assert.equal(flowStore.get().recStopLabel, "마치기 다시 확인");
    assert.equal(recStopDisplayLabel(flowStore.get().recStopLabel), "마치기 다시 확인");
    setRecStopFixup(false);
    assert.equal(
      JOIN_REASONS.sealed,
      "마치는 중이라 함께 녹음할 수 없습니다. 메모는 이 노트에 쓰세요.",
    );
    for (const text of [REC_STOP_FIXUP_LABEL, BACKEND_STOP_RETAIN_TEXT, JOIN_REASONS.sealed]) {
      assert.doesNotMatch(text, /마침/);
    }
  });
});
