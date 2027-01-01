/** Spoken languages; combinations keep the historical ko-mn wire format. */
const displayNames = new Intl.DisplayNames(["ko", "en"], { type: "language" });
export const SPEECH_LANGUAGES = [
  "ko", "mn", "uz", "en", "ru", "kk", "ky", "tg", "zh", "ja", "vi", "th", "id",
  "lo", "km", "tr", "ar", "es", "fr", "de",
].map((code) => [code, displayNames.of(code) ?? code] as const);

export function normalizeSpeechLanguage(value: unknown): string {
  if (typeof value !== "string" || value.length > 100) return "ko";
  const codes = new Set(value.trim().toLowerCase().replace(/[,+]/g, "-").split("-").map((code) => code.trim()));
  if ([...codes].some((code) => !SPEECH_LANGUAGES.some(([id]) => id === code))) return "ko";
  return SPEECH_LANGUAGES.filter(([id]) => codes.has(id)).map(([id]) => id).join("-") || "ko";
}
