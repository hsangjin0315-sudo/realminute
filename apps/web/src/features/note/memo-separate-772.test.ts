import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { newBlockId } from "./memo-ops.ts";

describe("newBlockId", () => {
  it("mints distinct ids on two tabs within the same millisecond", async () => {
    const frozen = 1761600000000;
    const restore = Date.now;
    Date.now = () => frozen;
    try {
      const tabA = await import(`./memo-ops.ts?tab=${"772a"}`) as typeof import("./memo-ops.ts");
      const tabB = await import(`./memo-ops.ts?tab=${"772b"}`) as typeof import("./memo-ops.ts");
      const a = tabA.newBlockId();
      const b = tabB.newBlockId();
      assert.notEqual(a, b, "same-ms ids from two tabs must differ");
      assert.match(a, /^[\w\-.]{1,64}$/);
      assert.match(b, /^[\w\-.]{1,64}$/);
      assert.notEqual(newBlockId(), newBlockId());
    } finally {
      Date.now = restore;
    }
  });
});