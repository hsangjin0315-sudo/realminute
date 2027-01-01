import assert from "node:assert/strict";
import { it } from "node:test";
import { config } from "../../lib/config.ts";
import { session } from "../../lib/csrf.ts";
import { EMPTY_LOCAL_INFO } from "./local-note.ts";
import { restoreRetainedInfo, retainedNotes } from "./note-store.ts";
import { asProductPage } from "../../lib/product-page.ts";

it("restores meeting information only when the stored owner is the page account", () => {
  session().userId = "demo-owner";
  const sid = "demo-shared-retained-info";
  restoreRetainedInfo([
    { sid, info: EMPTY_LOCAL_INFO, changes: { venue: "Unassigned venue" } },
    { sid, account: "demo-colleague", info: EMPTY_LOCAL_INFO, changes: { agenda: "Colleague agenda" } },
    { sid, account: "demo-owner", info: EMPTY_LOCAL_INFO, changes: { title: "Owner title" } },
  ]);
  assert.deepEqual(retainedNotes(sid).map((draft) => draft.changes), [{ title: "Owner title" }]);
});

it("restores information a proxy account kept under its e-mail", () => {
  asProductPage(true);
  config.userEmail = "owner@example.com";
  session().userId = "proxy-1";
  const sid = "demo-proxy-retained-info";
  restoreRetainedInfo([
    { sid, account: "other@example.com", info: EMPTY_LOCAL_INFO, changes: { agenda: "Other agenda" } },
    { sid, info: EMPTY_LOCAL_INFO, changes: { venue: "Unassigned venue" } },
    { sid, account: "owner@example.com", info: EMPTY_LOCAL_INFO, changes: { title: "Owner title" } },
  ]);
  assert.deepEqual(retainedNotes(sid).map((draft) => draft.changes), [{ title: "Owner title" }]);
  config.userEmail = "";
  asProductPage(false);
});
