import { fromWire } from "./memo-core.ts";
import type { Kept } from "./memo-sync.ts";
import { emailNoteAccount, noteAccount } from "../../lib/offline-shell.ts";

const sharedKeyOf = (sid: string) => `rmh:memo-kept:${sid}`;
const keyOf = (sid: string, account = noteAccount()) =>
  account ? `${sharedKeyOf(sid)}:${encodeURIComponent(account)}` : sharedKeyOf(sid);
const oldKeyOf = (sid: string) => `rmh:memo-pending:${sid}`;

export const isAccountLinesKey = (key: string): boolean => /^rmh:memo-kept:[^:]+:./.test(key);

function place(): Storage | null {
  try {
    return typeof localStorage !== "undefined" ? localStorage : null;
  } catch {
    return null;
  }
}

function readKey(store: Storage, key: string): Kept[] {
  try {
    const raw = JSON.parse(store.getItem(key) ?? "[]");
    return Array.isArray(raw) ? raw.filter((k): k is Kept => !!k && typeof k.id === "string" && typeof k.text === "string") : [];
  } catch {
    return [];
  }
}

function merge(list: Kept[], add: readonly Kept[]): Kept[] {
  const byId = new Map(list.map((k) => [k.id, k]));
  for (const k of add) byId.set(k.id, { id: k.id, text: k.text });
  return [...byId.values()];
}

export function keepLines(sid: string, kept: readonly Kept[]): boolean {
  const store = place();
  if (!store) return false;
  try {
    store.setItem(keyOf(sid), JSON.stringify(merge(readKey(store, keyOf(sid)), kept)));
    return true;
  } catch {
    return false;
  }
}

export function forgetKept(sid: string, ids: readonly string[]): void {
  const store = place();
  if (!store) return;
  try {
    const key = keyOf(sid);
    const left = readKey(store, key).filter((k) => !ids.includes(k.id));
    if (left.length) store.setItem(key, JSON.stringify(left));
    else store.removeItem(key);
  } catch {}
}

function takeOldStash(store: Storage, sid: string): Kept[] {
  const prefix = oldKeyOf(sid);
  const keys: string[] = [];
  for (let i = 0; i < store.length; i++) {
    const key = store.key(i);
    if (key === prefix || key?.startsWith(`${prefix}:`)) keys.push(key);
  }
  let kept: Kept[] = [];
  for (const key of keys) {
    try {
      const data = JSON.parse(store.getItem(key) ?? "null") as { sid?: unknown; blocks?: unknown } | null;
      if (data && (data.sid === undefined || data.sid === sid)) {
        kept = merge(kept, fromWire(data.blocks).filter((b) => b.text.trim()).map((b) => ({ id: b.id, text: b.text })));
      }
    } catch {}
  }
  if (kept.length && !keepLines(sid, kept)) return [];
  for (const key of keys) store.removeItem(key);
  return kept;
}

function takeLegacyAccountLines(store: Storage, sid: string): void {
  const legacy = emailNoteAccount();
  if (!legacy) return;
  const from = keyOf(sid, legacy);
  const lines = readKey(store, from);
  if (!lines.length) return;
  store.setItem(keyOf(sid), JSON.stringify(merge(lines, readKey(store, keyOf(sid)))));
  store.removeItem(from);
}

export function migrateAndReadKeptLines(sid: string): Kept[] {
  const store = place();
  if (!store) return [];
  try {
    if (!noteAccount()) takeOldStash(store, sid);
    takeLegacyAccountLines(store, sid);
    return readKey(store, keyOf(sid));
  } catch {
    return [];
  }
}
