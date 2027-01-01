import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { filterLanguages, languageChips, splitLanguages, toggleLanguage } from "./speech-lang-pick.ts";

const codes = (rows: readonly (readonly [string, string])[]) => rows.map(([c]) => c);

describe("language picker logic", () => {
  it("filters by Korean name, English name and code", () => {
    assert.ok(codes(filterLanguages("영")).includes("en"));
    assert.ok(codes(filterLanguages("en")).includes("en"));
    assert.deepEqual(codes(filterLanguages("uz")), ["uz"]);
    assert.ok(codes(filterLanguages("우즈")).includes("uz"));
    assert.deepEqual(codes(filterLanguages("zzzz")), []);
    assert.equal(filterLanguages("  ").length, filterLanguages("").length);
  });

  it("keeps every chosen language in 선택됨 and filters only the rest", () => {
    const { selected, rest } = splitLanguages("ko", "영");
    assert.deepEqual(codes(selected), ["ko"]);
    assert.ok(codes(rest).includes("en"));
    assert.ok(!codes(rest).includes("ko"));
    const none = splitLanguages("ko", "zzzz");
    assert.deepEqual(codes(none.selected), ["ko"]);
    assert.deepEqual(none.rest, []);
  });

  it("moves a chosen language up from the list into 선택됨", () => {
    const before = splitLanguages("ko");
    assert.ok(codes(before.rest).includes("en"));
    const after = splitLanguages(toggleLanguage("ko", "en"));
    assert.deepEqual(codes(after.selected), ["ko", "en"]);
    assert.ok(!codes(after.rest).includes("en"));
    assert.equal(after.rest.length, before.rest.length - 1);
  });

  it("keeps the stored wire format and never removes the last language", () => {
    assert.equal(toggleLanguage("ko", "uz"), "ko-uz");
    assert.equal(toggleLanguage("ru-ko", "uz"), "ko-uz-ru");
    assert.equal(toggleLanguage("ko-uz", "uz"), "ko");
    assert.equal(toggleLanguage("ko", "ko"), "ko");
  });

  it("makes short chip labels", () => {
    assert.deepEqual(languageChips("ko"), ["한국어"]);
    assert.equal(languageChips("ko-en").length, 2);
  });
});
