import { createStore } from "./store.ts";
import { LIST_CACHE_PREFIX, listCachePrefix } from "./swr-cache.ts";

export const FILTER_KEY = "ax-meetings-past-filter";
export const VIEW_KEY = `${FILTER_KEY}-view`;
const FILTER_OWNER = `${FILTER_KEY}-owner`;
export const meetingHistory = createStore({ revision: 0, user: "", signedOut: false });

function dropLists(keep?: string): void {
  try {
    for (let i = localStorage.length - 1; i >= 0; i--) {
      const key = localStorage.key(i);
      if (key?.startsWith(`${LIST_CACHE_PREFIX}:`) && !(keep && key.startsWith(keep))) localStorage.removeItem(key);
    }
  } catch {}
}

export function scopeHistory(user: string): void {
  const owner = listCachePrefix(user);
  dropLists(owner);
  meetingHistory.set(({ revision }) => ({ revision: revision + 1, user, signedOut: false }));
  try {
    if (sessionStorage.getItem(FILTER_OWNER) === owner) return;
    sessionStorage.removeItem(FILTER_KEY);
    sessionStorage.removeItem(VIEW_KEY);
    sessionStorage.setItem(FILTER_OWNER, owner);
  } catch {}
}

export function invalidateHistory(signedOut = false): void {
  dropLists();
  meetingHistory.set(({ revision }) => ({ revision: revision + 1, signedOut }));
}

export function forgetMeetingHistory(): void {
  invalidateHistory(true);
  try {
    for (const key of [FILTER_KEY, VIEW_KEY, FILTER_OWNER]) sessionStorage.removeItem(key);
  } catch {}
}
