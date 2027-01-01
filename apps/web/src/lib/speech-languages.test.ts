import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { SPEECH_LANGUAGES, normalizeSpeechLanguage } from "./speech-languages.ts";

describe("spoken languages", () => {
  it("keeps single languages and arbitrary combinations including Uzbek", () => {
    for (const [code] of SPEECH_LANGUAGES) assert.equal(normalizeSpeechLanguage(code), code);
    assert.equal(normalizeSpeechLanguage(" RU+UZ+KO "), "ko-uz-ru");
    assert.equal(normalizeSpeechLanguage("ko,mn"), "ko-mn");
    assert.equal(normalizeSpeechLanguage("ko, mn"), "ko-mn");
    assert.equal(normalizeSpeechLanguage("ko - mn"), "ko-mn");
    assert.equal(normalizeSpeechLanguage("uz-ko-uz"), "ko-uz");
    for (const value of [null, [], "", "ko-xx", "ko--uz"]) {
      assert.equal(normalizeSpeechLanguage(value), "ko");
    }
  });
});
