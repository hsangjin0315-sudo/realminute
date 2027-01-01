// A filter change made while the meeting list is loading must trigger a
// follow-up refresh so the visible list always matches the filter state (#609).
import { describe, it } from "node:test";
import assert from "node:assert/strict";

describe("filter change during list load triggers a follow-up refresh (#609)", () => {
  it("coalesces a filter change into a trailing sessions request", async () => {
    const storage = new Map<string, string>();
    (globalThis as any).location = { hash: "", pathname: "/", search: "" };
    (globalThis as any).sessionStorage = {
      getItem: (k: string) => storage.get(k) ?? null,
      setItem: (k: string, v: string) => void storage.set(k, v),
      removeItem: (k: string) => void storage.delete(k),
    };
    (globalThis as any).localStorage = {
      getItem: (k: string) => storage.get(k) ?? null,
      setItem: (k: string, v: string) => void storage.set(k, v),
      removeItem: (k: string) => void storage.delete(k),
    };
    const seen: string[] = [];
    const resolvers: Array<(v: Response) => void> = [];
    (globalThis as any).fetch = (url: string) => {
      seen.push(String(url));
      if (String(url).includes("/api/meetings/facets")) {
        return Promise.resolve(Response.json({ ok: true, projects: [], participants: [] }));
      }
      return new Promise<Response>((resolve) => { resolvers.push(resolve); });
    };
    const answerOne = () => {
      const r = resolvers.shift()!;
      r(Response.json({ ok: true, sessions: [], total: 0 }));
    };

    const past = await import("./past-store.ts");
    past.pastStore.set({
      filters: { ...past.pastStore.get().filters, q: "", project: "" },
      loading: false,
    } as any);

    const first = past.refreshSessions(true);
    await new Promise((r) => setTimeout(r, 10));
    assert.equal(past.pastStore.get().loading, true);

    past.setFilter("project", "alpha" as any);
    await new Promise((r) => setTimeout(r, 10));
    assert.equal(
      seen.filter((u) => u.includes("sessions")).length,
      1,
      "only the stale request is in flight while loading",
    );

    answerOne();
    await first;
    for (let i = 0; i < 50 && seen.filter((u) => u.includes("sessions")).length < 2; i++) {
      await new Promise((r) => setTimeout(r, 10));
    }
    const sessionsReqs = seen.filter((u) => u.includes("sessions"));
    assert.equal(sessionsReqs.length, 2, "a trailing refresh follows the stale response");
    assert.match(sessionsReqs[1]!, /project=alpha/);
    assert.equal(past.pastStore.get().filters.project, "alpha");

    // Let the trailing refresh settle so loading returns to false.
    answerOne();
    for (let i = 0; i < 50 && past.pastStore.get().loading; i++) {
      await new Promise((r) => setTimeout(r, 10));
    }
    assert.equal(past.pastStore.get().loading, false);
  });
});
