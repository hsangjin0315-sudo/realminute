import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { audioStepLabels, donutCenter } from "./progress-donut-core.ts";

describe("wording bundle 885: step indicator and donut say one word", () => {
  it("labels the steps 전사 and 작성 완료, sending files with 보내기", () => {
    assert.deepEqual(audioStepLabels(), ["음성 접수", "전사", "작성·검토", "작성 완료"]);
    assert.equal(audioStepLabels("upload")[0], "파일 보내기");
    assert.equal(audioStepLabels("recording")[0], "녹음 저장");
    assert.equal(audioStepLabels()[1], "전사");
    assert.equal(audioStepLabels().at(-1), "작성 완료");
  });

  it("fills the donut center from the step name, so the last step reads 작성 완료", () => {
    assert.equal(
      donutCenter(audioStepLabels(), 3).big,
      "작성 완료",
    );
    assert.equal(donutCenter(["a", "b", "c", "완료"], 3).big, "완료");
  });
});
