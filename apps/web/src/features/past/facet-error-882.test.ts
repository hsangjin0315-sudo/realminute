import { afterEach, describe, it } from "node:test";
import assert from "node:assert/strict";
import { pastStore, refreshFacets } from "./past-store.ts";

const savedFetch = globalThis.fetch;

function mockFetch(handler: (url: string) => Response | Promise<Response>): void {
  globalThis.fetch = (async (url: unknown) => handler(String(url))) as typeof fetch;
}

const goodFacets = () => Response.json({ ok: true,
  projects: [{ key: "p1", label: "P1", count: 2 }],
  participants: [{ org: "O1", count: 1 }] });

describe("a facet-load failure surfaces its cause instead of staying silent", () => {
  afterEach(() => {
    globalThis.fetch = savedFetch;
    pastStore.set({ projectFacets: [], participantFacets: [], facetError: "" });
  });

  it("a good load fills the dropdowns and clears the error", async () => {
    pastStore.set({ projectFacets: [], participantFacets: [], facetError: "stale" });
    mockFetch(() => goodFacets());
    await refreshFacets();
    const st = pastStore.get();
    assert.equal(st.projectFacets.length, 1);
    assert.equal(st.participantFacets.length, 1);
    assert.equal(st.facetError, "");
  });

  it("a failed refresh keeps the stale options and records the cause", async () => {
    mockFetch(() => goodFacets());
    await refreshFacets();
    assert.equal(pastStore.get().projectFacets.length, 1);
    mockFetch(() => Response.json({ ok: false, error: "synthetic DB locked" }, { status: 500 }));
    await refreshFacets();
    const st = pastStore.get();
    assert.equal(st.projectFacets.length, 1, "stale options stay on screen");
    assert.match(st.facetError, /synthetic DB locked/);
    assert.match(st.facetError, /사업·참석자 목록을 불러오지 못했습니다/);
  });

  it("a retry after the failure replaces the stale options and clears the error", async () => {
    let failing = true;
    mockFetch(() => failing
      ? Response.json({ ok: false, error: "synthetic DB locked" }, { status: 500 })
      : Response.json({ ok: true,
        projects: [{ key: "p2", label: "P2", count: 1 }],
        participants: [] }));
    await refreshFacets();
    assert.ok(pastStore.get().facetError, "failure leaves an error");
    failing = false;
    await refreshFacets();
    const st = pastStore.get();
    assert.equal(st.facetError, "");
    assert.deepEqual(st.projectFacets, [{ value: "p2", label: "P2 (1)" }]);
  });

  it("a bodyless rejection still leaves an error instead of staying silent", async () => {
    mockFetch(() => new Response("", { status: 503 }));
    await refreshFacets();
    assert.ok(pastStore.get().facetError, "failure leaves an error");
  });
});
