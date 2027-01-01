import assert from "node:assert/strict";
import { test } from "node:test";
import { AUTH_FORMS, AUTH_TEXT, RESET_PAGE, isAuthKind, resetWayOf } from "./auth-forms.ts";

test("each reset way opens the page this server can finish, and an unknown one opens none", () => {
  assert.deepEqual(["mail", "code", "promote", "", "other", undefined].map((way) => RESET_PAGE[resetWayOf(way)]),
    ["forgot", "reset", "promote", "", "", ""]);
  assert.ok(isAuthKind("forgot") && isAuthKind("promote"));
});

test("every sign-in form names each of its fields in both languages", () => {
  for (const form of Object.values(AUTH_FORMS)) {
    for (const lang of ["ko", "en"] as const) {
      for (const field of form.fields) assert.ok(form[lang].labels[field], `${form.action} ${lang} ${field}`);
    }
  }
  for (const page of Object.values(RESET_PAGE)) if (page) assert.ok(AUTH_TEXT.ko.links[page] && AUTH_TEXT.en.links[page]);
});
