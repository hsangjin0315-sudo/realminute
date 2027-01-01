import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { cleanNoticeText, cleanUserError } from "./user-copy.ts";

describe("defensive notice copy", () => {
  it("drops entire diagnostics with Unicode paths from the work log and progress", () => {
    for (const raw of [
      "수정 실패: EACCES /tmp/합성 회의/녹음.webm",
      "수정 실패: /Users/가상/자료/안건.wav",
      "수정 실패: /合成 檔案/회의.wav",
      "수정 실패: /tmp/합성/파일.wav",
      "확인 중(/공유 폴더/🎙️)",
      "확인 중…/공유/파일",
      "수정 실패: \\\\합성 회의\\자료\\녹음.webm",
      "정리 중 「/합성 회의/녹음.webm」",
      "정리 중: ../합성 회의/녹음.webm",
    ]) {
      assert.equal(cleanUserError(raw), "작업이 끝나지 못했습니다. 잠시 뒤 다시 시도해 주세요.");
      assert.equal(cleanNoticeText(raw), "회의록을 작성하는 중입니다.");
    }
    for (const text of ["작성/검토 중입니다.", "전체 1/2 단계", "작업이 끝나지 못했습니다"]) {
      assert.equal(cleanUserError(text), text);
      assert.equal(cleanNoticeText(text), text);
    }
  });

  it("removes markup and raw tool lines from progress copy", () => {
    assert.equal(cleanNoticeText("회의록을 작성하는 중입니다"), "회의록을 작성하는 중입니다");
    assert.equal(cleanNoticeText("</content>"), "회의록을 작성하는 중입니다.");
    assert.equal(cleanNoticeText("read running"), "회의록을 작성하는 중입니다.");
    assert.doesNotMatch(cleanNoticeText("<content>회의록을 쓰는 중</content>"), /</);
  });

  it("maps internal failures to a plain cause and next action", () => {
    for (const raw of [
      "작성 실행 실패 (returncode=1): HTTP 429 quota at /home/demo",
      "서비스가 응답하지 않습니다 (HTTP 503)",
      "RuntimeError: /Users/demo/run.py failed",
      "검토 실패, 작성본 유지: 검토 실행 실패 (종료코드 1)",
      "스킬 산출 파일 없음 — stdout </content>",
    ]) {
      const shown = cleanUserError(raw);
      assert.match(shown, /[가-힣]/);
      for (const term of ["stdout", "returncode", "종료코드", "HTTP", "quota", "/home", "/Users", "</content>", "RuntimeError"]) {
        assert.ok(!shown.includes(term), `${term} in ${shown}`);
      }
    }
    assert.equal(cleanUserError("작업이 끝나지 못했습니다. 다시 시도해 주세요."), "작업이 끝나지 못했습니다. 다시 시도해 주세요.");
  });

  it("cleans legacy diagnostics, mixed progress and non-Korean text", () => {
    for (const raw of [
      "수정 실패: Permission denied at /srv/demo/folder/audio.webm",
      "Service Unavailable",
      "Writing a file",
    ]) {
      const shown = cleanUserError(raw);
      assert.match(shown, /[가-힣]/);
      assert.ok(!shown.includes("Permission denied") && !shown.includes("/srv/demo"), shown);
      assert.ok(!shown.includes("Service Unavailable") && !shown.includes("Writing a file"), shown);
    }
    for (const raw of ["정리 중 </content", "회의록 확인 중 Permission denied at /srv/demo/notes.txt", "Writing a file"]) {
      const shown = cleanNoticeText(raw);
      assert.match(shown, /[가-힣]/);
      assert.ok(!shown.includes("</content") && !shown.includes("/srv/demo"), shown);
      assert.ok(!shown.includes("Writing a file"), shown);
    }
  });
});
