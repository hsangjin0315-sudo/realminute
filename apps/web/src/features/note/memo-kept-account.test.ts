import assert from "node:assert/strict";
import { it } from "node:test";
import { config } from "../../lib/config.ts";
import { session } from "../../lib/csrf.ts";
import { forgetKept, keepLines, migrateAndReadKeptLines } from "./memo-kept.ts";
import { asProductPage } from "../../lib/product-page.ts";

it("offers a kept memo line only to the account that typed it", () => {
  const entries = new Map<string, string>();
  Object.defineProperty(globalThis, "localStorage", {
    configurable: true,
    value: {
      getItem: (key: string) => entries.get(key) ?? null,
      setItem: (key: string, value: string) => void entries.set(key, value),
      removeItem: (key: string) => void entries.delete(key),
      key: (i: number) => [...entries.keys()][i] ?? null,
      get length() { return entries.size; },
    },
  });
  const signIn = (who: string) => entries.set("realminute:device-recording-principal", who);
  signIn("demo-owner");
  assert.equal(keepLines("demo-meeting", [{ id: "l1", text: "Example unsent line" }]), true);
  const legacy = JSON.stringify([{ id: "legacy", text: "Example unassigned memo" }]);
  entries.set("rmh:memo-kept:demo-meeting", legacy);
  entries.set("rmh:memo-pending:demo-meeting", legacy);
  signIn("demo-other");
  assert.deepEqual(migrateAndReadKeptLines("demo-meeting"), []);
  forgetKept("demo-meeting", ["l1", "legacy"]);
  signIn("demo-owner");
  assert.deepEqual(migrateAndReadKeptLines("demo-meeting"), [{ id: "l1", text: "Example unsent line" }]);
  assert.equal(entries.get("rmh:memo-kept:demo-meeting"), legacy);
  assert.equal(entries.get("rmh:memo-pending:demo-meeting"), legacy);
});

it("gives a proxy account its lines kept under the e-mail and leaves everyone else's", () => {
  const entries = new Map<string, string>();
  Object.defineProperty(globalThis, "localStorage", {
    configurable: true,
    value: {
      getItem: (key: string) => entries.get(key) ?? null,
      setItem: (key: string, value: string) => void entries.set(key, value),
      removeItem: (key: string) => void entries.delete(key),
      key: (i: number) => [...entries.keys()][i] ?? null,
      get length() { return entries.size; },
    },
  });
  const signIn = (id: string, email: string) => { session().userId = id; config.userEmail = email; };
  asProductPage(true);
  signIn("", "owner@example.com");
  keepLines("demo-meeting", [{ id: "l1", text: "Example older line" }, { id: "l2", text: "Example older edit" }]);
  signIn("", "other@example.com");
  keepLines("demo-meeting", [{ id: "x1", text: "Example other line" }]);
  entries.set("rmh:memo-kept:demo-meeting", JSON.stringify([{ id: "u1", text: "Example unassigned line" }]));
  signIn("proxy-3", "third@example.com");
  assert.deepEqual(migrateAndReadKeptLines("demo-meeting"), []);
  config.localAuth = true;
  signIn("local-1", "owner@example.com");
  assert.deepEqual(migrateAndReadKeptLines("demo-meeting"), []);
  config.localAuth = false;
  signIn("proxy-1", "owner@example.com");
  keepLines("demo-meeting", [{ id: "l2", text: "Example newer edit" }]);
  const own = [{ id: "l1", text: "Example older line" }, { id: "l2", text: "Example newer edit" }];
  assert.deepEqual(migrateAndReadKeptLines("demo-meeting"), own);
  assert.deepEqual(migrateAndReadKeptLines("demo-meeting"), own);
  forgetKept("demo-meeting", ["l1", "l2"]);
  assert.deepEqual(migrateAndReadKeptLines("demo-meeting"), []);
  assert.deepEqual([...entries.keys()].sort(), ["rmh:memo-kept:demo-meeting", "rmh:memo-kept:demo-meeting:other%40example.com"]);
  signIn("", "");
  asProductPage(false);
});
