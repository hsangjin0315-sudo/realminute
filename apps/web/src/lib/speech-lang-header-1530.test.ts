import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { headerLanguageDisabledReason, resolveHeaderSpeechLanguage } from "./speech-lang-pick.ts";

describe("note header conversation language control", () => {
  it("falls back to a usable default when the note stores no language", () => {
    assert.equal(resolveHeaderSpeechLanguage(undefined, undefined), "ko");
    assert.equal(resolveHeaderSpeechLanguage(undefined, "ko-mn"), "ko-mn");
  });

  it("prefers the stored note language and normalizes it", () => {
    assert.equal(resolveHeaderSpeechLanguage("uz", "ko"), "uz");
    assert.equal(resolveHeaderSpeechLanguage("xx-??", "ko"), "ko");
    assert.equal(resolveHeaderSpeechLanguage("", "mn"), "ko");
  });

  it("stays usable once the note is bound and loaded, otherwise names the cause and the next step", () => {
    assert.equal(headerLanguageDisabledReason(true), null);
    const reason = headerLanguageDisabledReason(false);
    assert.match(reason ?? "", /읽는 중/);
    assert.match(reason ?? "", /다시 시도/);
  });
});
