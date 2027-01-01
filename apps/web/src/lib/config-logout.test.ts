import assert from "node:assert/strict";
import { describe, it } from "node:test";

async function configFor(dataset: Record<string, string>) {
  (globalThis as { document?: unknown }).document = { getElementById: () => ({ dataset }) };
  const url = `./config.ts?${Object.keys(dataset).join("-")}-${Math.random()}`;
  return (await import(url)).config as { canLogout: boolean };
}

describe("hosts declare whether logging out exists", () => {
  it("offers logout by default", async () => {
    assert.equal((await configFor({})).canLogout, true);
    assert.equal((await configFor({ logoutCsrf: "token" })).canLogout, true);
  });

  it("hides logout when the host has no login", async () => {
    assert.equal((await configFor({ logout: "none" })).canLogout, false);
  });
});
