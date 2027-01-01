import assert from "node:assert/strict";
import { describe, it } from "node:test";

async function confirmShownFor(dataset: Record<string, string>) {
  (globalThis as { document?: unknown }).document = { getElementById: () => ({ dataset }) };
  const tag = `?${Object.values(dataset).join("-")}-${Math.random()}`;
  const source = await import(`./config.ts${tag}`);
  return source.WIKI_FEATURES as boolean;
}

describe("who sees the confirm controls", () => {
  it("shows them when the server lists the wiki", async () => {
    assert.equal(await confirmShownFor({ features: "review wiki", admin: "0" }), true);
  });

  it("keeps them hidden when the server leaves it out, even for an administrator", async () => {
    assert.equal(await confirmShownFor({ features: "review", admin: "1" }), false);
  });

  it("shows them on the portal page, which sends no list", async () => {
    assert.equal(await confirmShownFor({}), true);
  });
});
