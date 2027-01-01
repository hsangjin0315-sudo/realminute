import assert from "node:assert/strict";
import { afterEach, describe, it } from "node:test";
import {
  captionStreamPref,
  createCaptionStreamPref,
  DEFAULT_TRANSLATION_LANG,
  getLastTranslationLang,
  isCaptionStreamEnabled,
  resetCaptionStreamPrefForTest,
  setCaptionStreamEnabled,
  setLastTranslationLang,
  STREAM_ENABLED_KEY,
  TRANSLATION_LANG_KEY,
} from "./caption-stream-pref.ts";

function memoryStorage(initial: Record<string, string> = {}) {
  const data = new Map<string, string>(Object.entries(initial));
  return {
    getItem: (key: string) => data.get(key) ?? null,
    setItem: (key: string, value: string) => { data.set(key, value); },
    removeItem: (key: string) => { data.delete(key); },
    snapshot: () => Object.fromEntries(data.entries()),
  };
}

describe("caption-stream-pref", () => {
  afterEach(() => {
    resetCaptionStreamPrefForTest();
  });

  it("defaults to stream disabled and English translation target", () => {
    const pref = createCaptionStreamPref(() => memoryStorage());
    assert.equal(pref.isStreamEnabled(), false);
    assert.equal(pref.getLastTranslationLang(), DEFAULT_TRANSLATION_LANG);
    assert.deepEqual(pref.store.get(), { streamEnabled: false, lastTranslationLang: "en" });
  });

  it("loads persisted values and falls back on invalid storage entries", () => {
    const enabled = createCaptionStreamPref(() => memoryStorage({
      [STREAM_ENABLED_KEY]: "1",
      [TRANSLATION_LANG_KEY]: "ja",
    }));
    assert.equal(enabled.isStreamEnabled(), true);
    assert.equal(enabled.getLastTranslationLang(), "ja");

    const invalid = createCaptionStreamPref(() => memoryStorage({
      [STREAM_ENABLED_KEY]: "maybe",
      [TRANSLATION_LANG_KEY]: "not-a-lang",
    }));
    assert.equal(invalid.isStreamEnabled(), false);
    assert.equal(invalid.getLastTranslationLang(), "en");
  });

  it("persists stream toggle and remembered translation language across reloads", () => {
    const storage = memoryStorage();
    const first = createCaptionStreamPref(() => storage);
    first.setStreamEnabled(true);
    first.setLastTranslationLang("fr");
    first.setLastTranslationLang("bogus-code");
    assert.equal(storage.snapshot()[STREAM_ENABLED_KEY], "1");
    assert.equal(storage.snapshot()[TRANSLATION_LANG_KEY], "fr");

    const reloaded = createCaptionStreamPref(() => storage);
    assert.equal(reloaded.isStreamEnabled(), true);
    assert.equal(reloaded.getLastTranslationLang(), "fr");

    reloaded.setStreamEnabled(false);
    assert.equal(storage.snapshot()[STREAM_ENABLED_KEY], "0");
    reloaded.resetForTest();
    assert.equal(reloaded.isStreamEnabled(), false);
    assert.equal(reloaded.getLastTranslationLang(), "en");
    assert.deepEqual(storage.snapshot(), {});
  });

  it("survives missing or throwing storage without throwing", () => {
    const noStorage = createCaptionStreamPref(() => null);
    assert.equal(noStorage.isStreamEnabled(), false);
    assert.doesNotThrow(() => noStorage.setStreamEnabled(true));
    assert.equal(noStorage.isStreamEnabled(), true);
    assert.doesNotThrow(() => noStorage.setLastTranslationLang("es"));
    assert.equal(noStorage.getLastTranslationLang(), "es");

    const throwing = createCaptionStreamPref(() => ({
      getItem() { throw new Error("blocked"); },
      setItem() { throw new Error("quota"); },
      removeItem() { throw new Error("blocked"); },
    }));
    assert.equal(throwing.isStreamEnabled(), false);
    assert.equal(throwing.getLastTranslationLang(), "en");
    assert.doesNotThrow(() => throwing.setStreamEnabled(true));
    assert.equal(throwing.isStreamEnabled(), true);
  });

  it("notifies shared store subscribers and resets cleanly", () => {
    const seen: Array<{ streamEnabled: boolean; lastTranslationLang: string }> = [];
    const unsubscribe = captionStreamPref.subscribe(() => {
      seen.push(captionStreamPref.get());
    });
    try {
      setCaptionStreamEnabled(true);
      setLastTranslationLang("de");
      assert.equal(isCaptionStreamEnabled(), true);
      assert.equal(getLastTranslationLang(), "de");
      assert.deepEqual(seen, [
        { streamEnabled: true, lastTranslationLang: "en" },
        { streamEnabled: true, lastTranslationLang: "de" },
      ]);
      resetCaptionStreamPrefForTest();
      assert.equal(isCaptionStreamEnabled(), false);
      assert.equal(getLastTranslationLang(), "en");
    } finally {
      unsubscribe();
    }
  });
});
