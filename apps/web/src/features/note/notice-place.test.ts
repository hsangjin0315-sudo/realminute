import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { noticesOnPage } from "./device.ts";

describe("device notices render in exactly one place", () => {
  it("a wide screen shows them in the visible dock, never also above the page", () => {
    for (const mobileView of ["list", "detail"] as const) assert.equal(noticesOnPage({ dock: true, desktop: true, mobileView }), false, mobileView);
  });
  it("a phone list hides the dock, so the page shows them", () => {
    assert.equal(noticesOnPage({ dock: true, desktop: false, mobileView: "list" }), true);
    assert.equal(noticesOnPage({ dock: true, desktop: false, mobileView: "detail" }), false);
  });
  it("without a dock the page shows them on any screen", () => {
    for (const desktop of [true, false]) assert.equal(noticesOnPage({ dock: false, desktop, mobileView: "detail" }), true);
  });
});
