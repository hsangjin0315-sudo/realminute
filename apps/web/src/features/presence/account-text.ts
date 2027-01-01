import { isAccountNoteKey } from "../note/local-note.ts";
import { isAccountLinesKey } from "../note/memo-kept.ts";
import { DEVICE_DRAFT_KEY, keepAccountDrafts } from "../note/note-store.ts";
import { isAccountEditKey } from "../workspace/backfill.ts";

export function keepAccountText(): boolean {
  const keys = Array.from({ length: localStorage.length }, (_, i) => localStorage.key(i) ?? "");
  for (const key of keys) {
    if (key === DEVICE_DRAFT_KEY) keepAccountDrafts();
    else if (![isAccountNoteKey, isAccountLinesKey, isAccountEditKey].some((owned) => owned(key))) localStorage.removeItem(key);
  }
  globalThis.sessionStorage?.clear();
  return true;
}
