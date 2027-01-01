import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { micErrorMessage } from "./flow.ts";

const named = (name: string) => Object.assign(new Error("boom"), { name });

describe("mic fallback names the cause and the next step", () => {
  it("shows an unknown error name with a retry step", () => {
    const text = micErrorMessage(named("TypeError"));
    assert.match(text, /\(TypeError\)/);
    assert.match(text, /다시/);
    assert.match(text, /메모는 그대로 보관됩니다/);
  });

  it("shows another unknown error name with a permission check", () => {
    const text = micErrorMessage(named("InvalidStateError"));
    assert.match(text, /\(InvalidStateError\)/);
    assert.match(text, /확인한 뒤/);
  });

  it("still gives a next step when there is no usable cause", () => {
    for (const err of [new Error("weird"), "boom", undefined, null]) {
      const text = micErrorMessage(err);
      assert.match(text, /마이크를 쓸 수 없습니다/);
      assert.match(text, /확인한 뒤 다시 누르세요/);
      assert.match(text, /메모는 그대로 보관됩니다/);
    }
  });
});
