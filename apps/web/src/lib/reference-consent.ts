import { ApiError } from "./api.ts";
import { createStore } from "./store.ts";
import { applyLocalReferenceConsent } from "../features/note/options.ts";

export type ReferenceConsentDecision = "once" | "always" | "without";

export interface ReferenceConsentPayload {
  decision: ReferenceConsentDecision;
  places: string[];
}

export type ReferenceConsentChoice =
  | { kind: "decide"; decision: ReferenceConsentDecision; places: string[] }
  | { kind: "cancel" };

export interface ReferenceConsentPending {
  places: string[];
  missingPlaces: string[];
  choice: string;
  choose: (result: ReferenceConsentChoice) => void;
}

export const referenceConsentChoice = createStore<{ pending: ReferenceConsentPending | null }>({ pending: null });

export class ReferenceConsentCancelled extends Error {
  constructor() {
    super("사내 자료 확인을 닫았습니다. 입력은 그대로 남아 있습니다.");
  }
}

export function parseReferenceConsentConflict(err: unknown): { places: string[]; missingPlaces: string[]; choice: string } | null {
  if (!(err instanceof ApiError) || err.status !== 409 || err.data?.block !== "reference-consent-required") {
    return null;
  }
  const rawPlaces = err.data.places;
  const places = Array.isArray(rawPlaces)
    ? rawPlaces.filter((p): p is string => typeof p === "string" && p.length > 0)
    : [];
  if (places.length === 0) return null;
  const rawMissing = err.data.missing_places;
  const missingPlaces = Array.isArray(rawMissing)
    ? rawMissing.filter((p): p is string => typeof p === "string" && p.length > 0)
    : places;
  const choice = typeof err.data.choice === "string" ? err.data.choice : "";
  return { places, missingPlaces, choice };
}

export async function askReferenceConsent(
  req: { places: string[]; missingPlaces: string[]; choice: string },
  current: () => boolean = () => true,
): Promise<ReferenceConsentChoice> {
  if (!current()) return { kind: "cancel" };
  referenceConsentChoice.get().pending?.choose({ kind: "cancel" });
  const result = await new Promise<ReferenceConsentChoice>((resolve) => {
    const pending: ReferenceConsentPending = {
      places: req.places,
      missingPlaces: req.missingPlaces,
      choice: req.choice,
      choose(answer) {
        if (referenceConsentChoice.get().pending !== pending) return;
        referenceConsentChoice.set({ pending: null });
        resolve(answer);
      },
    };
    referenceConsentChoice.set({ pending });
  });
  return current() ? result : { kind: "cancel" };
}

export async function withReferenceConsent<T>(
  send: (consent?: ReferenceConsentPayload) => Promise<T>,
  current: () => boolean = () => true,
): Promise<T> {
  let consent: ReferenceConsentPayload | undefined;
  for (;;) {
    try {
      return await send(consent);
    } catch (err) {
      const conflict = parseReferenceConsentConflict(err);
      if (!conflict) throw err;
      const answer = await askReferenceConsent(conflict, current);
      if (answer.kind === "cancel") throw new ReferenceConsentCancelled();
      if (answer.decision === "always") {
        applyLocalReferenceConsent(answer.places, "always");
      }
      consent = { decision: answer.decision, places: answer.places };
    }
  }
}
