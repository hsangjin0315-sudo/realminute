import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { noticeView } from "./device-notices.ts";
import {
  attachmentsHoldContinue,
  CHUNK_LOSS_HEAD,
  CHUNK_UNASSEMBLED_HEAD,
  chunkLossDetail,
  CLOUD_CHUNK_LOSS_HEAD,
  EXCLUDED_CHUNK_HEAD,
  excludedChunkDetail,
  SELECTIVE_MAKE_LABEL,
  UPLOAD_BTN_LABEL,
  showShortGate,
} from "./flow.ts";
import { flowStore, setFloatState } from "./flow-store.ts";

describe("wording bundle 886: halted recording keeps ids out of the sentence", () => {
  it("leads with what happened and what to do, without counters or session ids", () => {
    for (const head of [CHUNK_LOSS_HEAD, CLOUD_CHUNK_LOSS_HEAD, CHUNK_UNASSEMBLED_HEAD]) {
      assert.match(head, /회의록을 만들지 않았습니다/);
      assert.match(head, /이 기기에 남아 있습니다/);
      assert.match(head, /목록에서 이 회의를 열어 다시 보내세요/);
      assert.doesNotMatch(head, /조각/);
      assert.doesNotMatch(head, /세션/);
      assert.doesNotMatch(head, /번호/);
      assert.doesNotMatch(head, /마치지 않았습니다/);
      assert.doesNotMatch(head, /운영자/);
      assert.doesNotMatch(head, /[0-9]/);
    }
    assert.match(CHUNK_LOSS_HEAD, /서버에 도착하지 않아/);
    assert.match(CLOUD_CHUNK_LOSS_HEAD, /클라우드에 도착하지 않아/);
  });

  it("names the received-but-unassembled failure accurately", () => {
    assert.match(CHUNK_UNASSEMBLED_HEAD, /붙이지 못해/);
    assert.doesNotMatch(CHUNK_UNASSEMBLED_HEAD, /도착하지 않아/);
  });

  it("keeps the session, the missing pieces and the cause in the detail", () => {
    const detail = chunkLossDetail("세션 demo-sid", "3건(1, 2, 5번)", "서버 응답 없음");
    assert.match(detail, /세션 demo-sid/);
    assert.match(detail, /빠진 조각 3건\(1, 2, 5번\)/);
  });

  it("names the visible continue button for every origin", () => {
    assert.equal(SELECTIVE_MAKE_LABEL, "선택대로 회의록 만들기");
    for (const origin of ["recording", "upload"]) {
      const cont = attachmentsHoldContinue(origin);
      assert.ok(cont.includes(`「${SELECTIVE_MAKE_LABEL}」`), origin);
      assert.doesNotMatch(cont, /중지 버튼/);
      assert.doesNotMatch(cont, /올리기 버튼/);
    }
    const short = attachmentsHoldContinue("short");
    assert.ok(short.includes(`「${UPLOAD_BTN_LABEL}」`));
    assert.doesNotMatch(short, /만들기를 다시/);
  });

  it("splits the auto-stopped tail warning from its diagnostic detail", () => {
    assert.match(EXCLUDED_CHUNK_HEAD, /서버가 먼저 마쳐 뒤에 도착한 일부는 회의록에 들어가지 않습니다/);
    assert.doesNotMatch(EXCLUDED_CHUNK_HEAD, /[0-9]/);
    assert.doesNotMatch(EXCLUDED_CHUNK_HEAD, /자세히/);
    assert.doesNotMatch(EXCLUDED_CHUNK_HEAD, /전사 범위/);
    assert.doesNotMatch(EXCLUDED_CHUNK_HEAD, /자동 종료/);
    assert.equal(excludedChunkDetail(2, "5, 9"), "빠진 조각 2건(5, 9번)");
  });

  it("carries the dock detail beside the plain line, not inside it", () => {
    const saved = structuredClone(flowStore.get());
    try {
      setFloatState("녹음이 끝났습니다. 회의록을 만듭니다.", { detail: excludedChunkDetail(2, "5, 9") });
      assert.doesNotMatch(flowStore.get().stateText, /[0-9]/);
      assert.equal(flowStore.get().stateDetail, "빠진 조각 2건(5, 9번)");
      setFloatState("녹음이 끝났습니다. 회의록을 만듭니다.");
      assert.equal(flowStore.get().stateDetail, null);
    } finally {
      flowStore.set(saved);
    }
  });

  it("carries the short-gate detail beside the plain prompt", () => {
    const saved = structuredClone(flowStore.get());
    try {
      showShortGate(45, "짧은 녹음이라 보관만 했습니다.", excludedChunkDetail(2, "5, 9"));
      assert.match(flowStore.get().stateText, /짧은 녹음이라 보관만 했습니다/);
      assert.doesNotMatch(flowStore.get().stateText, /빠진 조각/);
      assert.equal(flowStore.get().stateDetail, "빠진 조각 2건(5, 9번)");
    } finally {
      flowStore.set(saved);
    }
  });

  it("shows the detail behind the notice fold while the body stays plain", () => {
    const detail = chunkLossDetail("세션 demo-sid", "1번", "서버 응답 없음");
    const v = noticeView({
      key: "k",
      what: "녹음",
      meeting: { label: "m", sid: "demo-sid" },
      wholeAudio: "chunks",
      state: { kind: "halted", text: CHUNK_LOSS_HEAD, tone: "danger", kept: true, detail },
    });
    assert.equal(v.body, CHUNK_LOSS_HEAD);
    assert.equal(v.detail, detail);
    assert.ok(v.detail.includes("demo-sid"));
  });
});
