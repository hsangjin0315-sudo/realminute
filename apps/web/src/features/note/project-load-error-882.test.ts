import { afterEach, describe, it } from "node:test";
import assert from "node:assert/strict";
import { loadProjectOptions, optionsStore } from "./options.ts";

const savedFetch = globalThis.fetch;

function mockFetch(handler: (url: string) => Response | Promise<Response>): void {
  globalThis.fetch = (async (url: unknown) => handler(String(url))) as typeof fetch;
}

describe("a project-list failure names the server reason", () => {
  afterEach(() => {
    globalThis.fetch = savedFetch;
    optionsStore.set({ projectOptions: [], projectLoadError: "" });
  });

  it("keeps the loaded list and names the server reason", async () => {
    optionsStore.set({ projectOptions: [{ id: "demo-project", label: "Synthetic project" }], projectLoadError: "" });
    mockFetch((url) => url.includes("/api/meetings/projects")
      ? Response.json({ ok: false, error: "synthetic wiki outage" }, { status: 503 })
      : Response.json({ ok: true }));
    await loadProjectOptions();
    const st = optionsStore.get();
    assert.equal(st.projectOptions.length, 1, "existing selection stays");
    assert.equal(st.projectOptions[0]?.id, "demo-project");
    assert.match(st.projectLoadError, /synthetic wiki outage/);
    assert.match(st.projectLoadError, /보관돼 있습니다/);
  });

  it("a bodyless rejection still leaves an error instead of staying silent", async () => {
    mockFetch(() => new Response("", { status: 503 }));
    await loadProjectOptions();
    assert.ok(optionsStore.get().projectLoadError, "failure leaves an error");
  });

  it("a retry after the failure replaces the list and clears the error", async () => {
    let failing = true;
    mockFetch((url) => {
      if (!url.includes("/api/meetings/projects")) return Response.json({ ok: true });
      return failing
        ? Response.json({ ok: false, error: "synthetic wiki outage" }, { status: 503 })
        : Response.json({ ok: true, projects: [{ id: "demo-2", label: "Example two" }] });
    });
    await loadProjectOptions();
    assert.ok(optionsStore.get().projectLoadError, "failure leaves an error");
    failing = false;
    await loadProjectOptions();
    const st = optionsStore.get();
    assert.equal(st.projectLoadError, "");
    assert.deepEqual(st.projectOptions, [{ id: "demo-2", label: "Example two" }]);
  });
});
