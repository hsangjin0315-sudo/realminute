import { translationLanguageName } from "./caption-translation-languages.ts";
import { createStore, type Store } from "./store.ts";

export type CaptionStreamPref = Readonly<{
  streamEnabled: boolean;
  lastTranslationLang: string;
}>;

export const STREAM_ENABLED_KEY = "rm-caption-stream-enabled-v1";
export const TRANSLATION_LANG_KEY = "rm-caption-translate-lang-v1";
export const DEFAULT_TRANSLATION_LANG = "en";

type StorageLike = Pick<Storage, "getItem" | "setItem" | "removeItem">;

function defaultStorage(): StorageLike | null {
  try {
    return typeof localStorage === "undefined" ? null : localStorage;
  } catch {
    return null;
  }
}

function readStreamEnabled(storage: StorageLike | null): boolean {
  if (!storage) return false;
  try {
    return storage.getItem(STREAM_ENABLED_KEY) === "1";
  } catch {
    return false;
  }
}

function normalizeTranslationLang(raw: unknown): string {
  if (typeof raw !== "string") return DEFAULT_TRANSLATION_LANG;
  const trimmed = raw.trim();
  return translationLanguageName(trimmed) ? trimmed : DEFAULT_TRANSLATION_LANG;
}

function readTranslationLang(storage: StorageLike | null): string {
  if (!storage) return DEFAULT_TRANSLATION_LANG;
  try {
    return normalizeTranslationLang(storage.getItem(TRANSLATION_LANG_KEY));
  } catch {
    return DEFAULT_TRANSLATION_LANG;
  }
}

function writeStorage(storage: StorageLike | null, key: string, value: string): void {
  if (!storage) return;
  try {
    storage.setItem(key, value);
  } catch {}
}

function removeStorage(storage: StorageLike | null, key: string): void {
  if (!storage) return;
  try {
    storage.removeItem(key);
  } catch {}
}

export function createCaptionStreamPref(getStorage: () => StorageLike | null = defaultStorage): {
  store: Store<CaptionStreamPref>;
  isStreamEnabled(): boolean;
  setStreamEnabled(enabled: boolean): void;
  getLastTranslationLang(): string;
  setLastTranslationLang(code: string): void;
  resetForTest(): void;
} {
  const initialStorage = getStorage();
  const store = createStore<CaptionStreamPref>({
    streamEnabled: readStreamEnabled(initialStorage),
    lastTranslationLang: readTranslationLang(initialStorage),
  });
  return {
    store,
    isStreamEnabled: () => store.get().streamEnabled,
    setStreamEnabled(enabled: boolean) {
      const next = Boolean(enabled);
      writeStorage(getStorage(), STREAM_ENABLED_KEY, next ? "1" : "0");
      store.set({ streamEnabled: next });
    },
    getLastTranslationLang: () => store.get().lastTranslationLang,
    setLastTranslationLang(code: string) {
      const trimmed = typeof code === "string" ? code.trim() : "";
      if (!translationLanguageName(trimmed)) return;
      writeStorage(getStorage(), TRANSLATION_LANG_KEY, trimmed);
      store.set({ lastTranslationLang: trimmed });
    },
    resetForTest() {
      const storage = getStorage();
      removeStorage(storage, STREAM_ENABLED_KEY);
      removeStorage(storage, TRANSLATION_LANG_KEY);
      store.set({
        streamEnabled: false,
        lastTranslationLang: DEFAULT_TRANSLATION_LANG,
      });
    },
  };
}

const shared = createCaptionStreamPref();

export const captionStreamPref: Store<CaptionStreamPref> = shared.store;

export function isCaptionStreamEnabled(): boolean {
  return shared.isStreamEnabled();
}

export function setCaptionStreamEnabled(enabled: boolean): void {
  shared.setStreamEnabled(enabled);
}

export function getLastTranslationLang(): string {
  return shared.getLastTranslationLang();
}

export function setLastTranslationLang(code: string): void {
  shared.setLastTranslationLang(code);
}

export function resetCaptionStreamPrefForTest(): void {
  shared.resetForTest();
}
