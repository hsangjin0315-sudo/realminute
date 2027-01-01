import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { recSetupStore, recSetupValues } from "./rec-setup.ts";
import { flowStore } from "./flow-store.ts";
import { LANG_LABEL } from "../../lib/policy.ts";

describe("document language option removed from the screen", () => {
  it("still reads a stored 한·영 value for a global audience and sends it as before", () => {
    flowStore.set({ isRecording: false, recStartWall: 0 });
    recSetupStore.set({ speechLanguage: "ko", audience: "global", language: "ko-en", extraPaths: "" });
    assert.equal(recSetupValues().language, "ko-en");
  });

  it("has no label for the unsupported mixed-language option", () => {
    assert.equal("ko-en" in LANG_LABEL, false);
  });
});
