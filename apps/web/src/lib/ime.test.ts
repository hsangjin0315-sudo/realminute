import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { isImeComposing } from "./ime.ts";

const key = (isComposing: boolean, keyCode: number) => ({ nativeEvent: { isComposing }, keyCode });

describe("Enter while a Korean syllable is still being composed", () => {
  it("is ignored when the browser reports composition", () => {
    assert.equal(isImeComposing(key(true, 13)), true);
  });

  it("is ignored when Safari reports the confirming keydown after composition ended", () => {
    assert.equal(isImeComposing(key(false, 229)), true);
  });

  it("acts on a plain Enter", () => {
    assert.equal(isImeComposing(key(false, 13)), false);
  });
});
