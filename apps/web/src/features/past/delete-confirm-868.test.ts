import { afterEach, beforeEach, describe, it } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { reg } from "../../registry.ts";

const originalReg = { ...reg };
const originalFetch = globalThis.fetch;
const originalLocation = (globalThis as Record<string, unknown>).location;
const originalWindow = (globalThis as Record<string, unknown>).window;

describe("delete confirm asks for the shown meeting name (#868)", () => {
  beforeEach(() => {
    Object.assign(reg, originalReg);
    (globalThis as Record<string, unknown>).location = { hash: "" };
    (globalThis as Record<string, unknown>).window = {
      setTimeout: () => 0,
      clearTimeout: () => {},
      addEventListener: () => {},
      removeEventListener: () => {},
    };
    reg.flow = {} as typeof reg.flow;
  });

  afterEach(() => {
    Object.assign(reg, originalReg);
    globalThis.fetch = originalFetch;
    (globalThis as Record<string, unknown>).location = originalLocation;
    (globalThis as Record<string, unknown>).window = originalWindow;
  });
  it("phrase is the shown title; empty or session-id titles use the empty-title label", async () => {
    const { deleteConfirmPhrase } = await import("./past-store.ts");
    assert.equal(deleteConfirmPhrase("회의", "20261029_200741_회의"), "회의");
    assert.equal(deleteConfirmPhrase("주간 회의", "s1"), "주간 회의");
    assert.equal(deleteConfirmPhrase("  주간 회의  ", "s1"), "주간 회의");
    assert.equal(deleteConfirmPhrase("", "demo-untitled"), "제목 없는 회의");
    assert.equal(deleteConfirmPhrase("   ", "demo-untitled"), "제목 없는 회의");
    assert.equal(deleteConfirmPhrase("demo-untitled", "demo-untitled"), "제목 없는 회의");
  });

  it("typing the shown name enables delete, the hidden phrase does not", async () => {
    const { deleteConfirmPhrase } = await import("./past-store.ts");
    const phrase = deleteConfirmPhrase("회의", "20261029_200741_회의");
    assert.equal("회의".trim() === phrase, true);
    assert.equal("제목 없는 회의".trim() === phrase, false);
  });

  it("an untitled meeting asks for the label, never the session id", async () => {
    const { deleteConfirmPhrase } = await import("./past-store.ts");
    const phrase = deleteConfirmPhrase("demo-untitled", "demo-untitled");
    assert.equal(phrase, "제목 없는 회의");
    assert.equal(phrase.includes("demo-untitled"), false);
    assert.equal("제목 없는 회의".trim() === phrase, true);
  });

  it("an untitled meeting keeps the stored title on confirm", async () => {
    const originalFetch = globalThis.fetch;
    const seen: Record<string, unknown>[] = [];
    globalThis.fetch = (async (_url: unknown, init?: { body?: string }) => {
      seen.push(JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>);
      const path = String(_url);
      if (path.includes("/api/meetings/delete")) {
        return Response.json({ ok: true, session_id: "demo-untitled" }, { status: 200 });
      }
      return Response.json({ ok: true, sessions: [], total: 0 }, { status: 200 });
    }) as typeof fetch;
    try {
      const { onDeleteConfirm, openDeleteDialog, pastStore } = await import("./past-store.ts");
      pastStore.set({
        sessions: [],
        total: 0,
        listStatus: "",
        selected: null,
        viewSid: null,
        trashedSid: null,
        detailError: "",
      });
      openDeleteDialog("demo-untitled", "demo-untitled");
      await onDeleteConfirm();
      assert.equal(seen[0]?.["session_id"], "demo-untitled");
      assert.equal(seen[0]?.["confirm_title"], "demo-untitled");
    } finally {
      globalThis.fetch = originalFetch;
    }
  });

  it("opening delete for a blank title preserves the server confirmation value", async () => {
    const { deleteConfirmPhrase, openDeleteForCurrent, onDeleteConfirm, pastStore } = await import("./past-store.ts");
    const sid = "demo-blank-title";
    let confirmation: unknown;
    globalThis.fetch = (async (url: unknown, init?: { body?: string }) => {
      if (String(url).includes("/api/meetings/delete")) {
        confirmation = JSON.parse(String(init?.body)).confirm_title;
        return Response.json({ ok: false, error: "Demo recording remains active" }, { status: 409 });
      }
      return Response.json({ ok: true, session: { session_id: sid, title: "" } });
    }) as typeof fetch;
    pastStore.set({ viewSid: sid });
    await openDeleteForCurrent();
    assert.equal(pastStore.get().deleteDlg.title, "");
    assert.equal(deleteConfirmPhrase(pastStore.get().deleteDlg.title, sid), "제목 없는 회의");
    await onDeleteConfirm();
    assert.equal(confirmation, "");
    assert.match(pastStore.get().deleteDlg.error, /Demo recording remains active/);
  });

  it("DeleteDialog no longer swaps the shown name for the hidden phrase", () => {
    const src = readFileSync(join(import.meta.dirname, "DeleteDialog.tsx"), "utf8");
    assert.ok(!src.includes('d.title === "회의"'), "shown name 회의 must not map to the hidden phrase");
    assert.ok(src.includes("deleteConfirmPhrase(d.title, d.sid)"), "dialog phrases the shown title for its session");
  });

  it("confirm posts the shown title so the server display_title check passes", async () => {
    const originalFetch = globalThis.fetch;
    const seen: Record<string, unknown>[] = [];
    globalThis.fetch = (async (_url: unknown, init?: { body?: string }) => {
      seen.push(JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>);
      const path = String(_url);
      if (path.includes("/api/meetings/delete")) {
        return Response.json({ ok: true, session_id: "s1" }, { status: 200 });
      }
      return Response.json({ ok: true, sessions: [], total: 0 }, { status: 200 });
    }) as typeof fetch;
    try {
      const { onDeleteConfirm, openDeleteDialog, pastStore } = await import("./past-store.ts");
      pastStore.set({
        sessions: [],
        total: 0,
        listStatus: "",
        selected: null,
        viewSid: null,
        trashedSid: null,
        detailError: "",
      });
      openDeleteDialog("s1", "회의");
      await onDeleteConfirm();
      assert.equal(seen[0]?.["confirm_title"], "회의");
    } finally {
      globalThis.fetch = originalFetch;
    }
  });
});
