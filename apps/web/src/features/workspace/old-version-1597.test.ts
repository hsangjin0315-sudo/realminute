import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { editBlockReason, oldVersionNotice } from "./review-gate.ts";

const open = { currentVariant: "main", stage: "review_pending", coEditors: [] as string[] };

describe("old version screen notice", () => {
  it("stays empty on the latest version", () => {
    assert.equal(oldVersionNotice(2, 2), "");
    assert.equal(oldVersionNotice(0, 0), "");
  });

  it("names the viewed and latest versions on an old version", () => {
    assert.equal(
      oldVersionNotice(1, 2),
      "이전 판본(v1)을 보고 있습니다. 최신 판본은 v2입니다.",
    );
  });

  it("stays empty without version data", () => {
    assert.equal(oldVersionNotice(null, 2), "");
    assert.equal(oldVersionNotice(1, null), "");
    assert.equal(oldVersionNotice(1, undefined), "");
    assert.equal(oldVersionNotice(null, null), "");
  });

  it("keeps naming boundary versions", () => {
    assert.match(oldVersionNotice(0, 1), /이전 판본\(v0\)/);
    assert.match(oldVersionNotice(-1, 2), /이전 판본/);
    assert.match(oldVersionNotice(1, 999999), /v999999/);
  });

  it("pairs the banner with the exact old-version lock text", () => {
    assert.equal(
      editBlockReason({ ...open, currentVersion: 1, latestVersion: 2 }),
      "현재 판본(v2)에서만 고칠 수 있습니다.",
    );
  });
});
