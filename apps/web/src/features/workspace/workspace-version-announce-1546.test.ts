import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { followLiveVersion, wsStore } from "./workspace-store.ts";
import { __resetNoteFocusForTest, noteAnnounce } from "../past/note-announce.ts";

const initial = structuredClone(wsStore().get());

function openAt(version: number, latest: number): void {
  wsStore().set({
    sid: "meeting-live",
    currentVariant: "main",
    docHtml: `<p>v${version} body</p>`,
    docFailed: false,
    docRaw: "",
    mdHref: "#",
    transcriptTxtHref: "#",
    transcriptSrtHref: "#",
    currentVersion: version,
    currentMinutesRaw: `v${version} raw`,
    versionIndex: {
      current_version: latest,
      versions: Array.from({ length: latest }, (_, i) => ({ version: i + 1 })),
    } as never,
  });
}

function mockPeerVersion(version: number, html: string): void {
  mock.method(globalThis, "fetch", async (url: string) => {
    const u = new URL(url as string, "http://localhost");
    const path = u.pathname;
    if (path.endsWith("/minutes/html")) {
      return Response.json({ ok: true, html, version });
    }
    if (path.endsWith("/minutes/versions")) {
      return Response.json({
        ok: true,
        index: { current_version: version, versions: [{ version: 1 }, { version }] },
        confirmed: null,
        auto_publish: false,
      });
    }
    if (path.endsWith("/minutes")) return Response.json({ ok: true, minutes: `v${version} raw`, version });
    if (path.endsWith("/session")) return Response.json({ ok: true, session: { title: "meeting-live title" } });
    if (path.endsWith("/hwpx/status")) return Response.json({ ok: true, renders: [] });
    if (path.endsWith("/wiki/status")) {
      return Response.json({ ok: true, request: null, overview: null, version });
    }
    if (path.endsWith("/recovery/status")) return Response.json({ ok: true });
    return Response.json({ ok: true });
  });
}

describe("peer version announcements", () => {
  beforeEach(() => {
    wsStore().set(structuredClone(initial));
    __resetNoteFocusForTest();
  });
  afterEach(() => {
    mock.restoreAll();
    wsStore().set(structuredClone(initial));
    __resetNoteFocusForTest();
  });

  it("announces the peer version when the open note follows it", async () => {
    openAt(1, 1);
    mockPeerVersion(2, "<p>v2 body PEER-1546</p>");
    const followed = await followLiveVersion({ session_id: "meeting-live", minutes_current_version: 2 });
    assert.equal(followed, true);
    assert.equal(wsStore().get().currentVersion, 2);
    assert.match(wsStore().get().docHtml, /PEER-1546/);
    assert.equal(noteAnnounce.get().text, "새 판본 v2를 표시합니다.");
  });

  it("stays silent when the open note already shows the announced version", async () => {
    openAt(1, 1);
    let calls = 0;
    mock.method(globalThis, "fetch", async () => {
      calls += 1;
      return Response.json({ ok: true });
    });
    assert.equal(await followLiveVersion({ session_id: "meeting-live", minutes_current_version: 1 }), false);
    assert.equal(calls, 0);
    assert.equal(noteAnnounce.get().text, "");
  });

  it("stays silent when pinned to an old version while the list moves on", async () => {
    openAt(1, 2);
    mock.method(globalThis, "fetch", async (url: string) => {
      const u = new URL(url as string, "http://localhost");
      if (u.pathname.endsWith("/minutes/versions")) {
        return Response.json({
          ok: true,
          index: { current_version: 3, versions: [{ version: 1 }, { version: 2 }, { version: 3 }] },
          confirmed: null,
          auto_publish: false,
        });
      }
      throw new Error(`unexpected fetch ${u.pathname}`);
    });
    const followed = await followLiveVersion({ session_id: "meeting-live", minutes_current_version: 3 });
    assert.equal(followed, true);
    assert.equal(wsStore().get().currentVersion, 1);
    assert.equal(wsStore().get().docHtml, "<p>v1 body</p>");
    assert.equal(noteAnnounce.get().text, "");
  });
});
