import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { ApiError } from "./api.ts";
import { postTranscribe } from "./attachment-submission.ts";
import {
  ReferenceConsentCancelled,
  referenceConsentChoice,
  withReferenceConsent,
} from "./reference-consent.ts";
import {
  hasNoCompanySearch,
  requiresReferenceConsent,
  optionsStore,
  referenceConsentMode,
  saveReferenceConsent,
  type AuthorListing,
} from "../features/note/options.ts";

const LISTING: AuthorListing = {
  default: "spark",
  voice: ["gemini"],
  mcp_writers: ["spark"],
  reference_consent: {},
  choices: [
    { id: "spark", name: "Spark", sends_to: ["codex", "opencode"], excerpts: true },
    { id: "gemini", name: "Gemini", sends_to: ["gemini"], excerpts: false },
    { id: "none", name: "이번엔 AI 없이", sends_to: [], excerpts: true },
  ],
};

beforeEach(() => {
  optionsStore.set({ authorListing: structuredClone(LISTING) });
});

afterEach(() => {
  referenceConsentChoice.get().pending?.choose({ kind: "cancel" });
  mock.restoreAll();
  optionsStore.set({ authorListing: null });
});

async function waitForConsentModal() {
  for (let i = 0; i < 40 && !referenceConsentChoice.get().pending; i++) {
    await new Promise((r) => setImmediate(r));
  }
  const pending = referenceConsentChoice.get().pending;
  assert.ok(pending, "expected reference consent modal to open");
  return pending;
}

describe("reference consent options and dropdown helpers", () => {
  it("identifies mcp writers, no-company-search writers, and saved consent mode", () => {
    const legacy = { ...LISTING, mcp_writers: [], reference_consent_writers: ["spark"] };
    assert.equal(requiresReferenceConsent(LISTING, "spark"), true);
    assert.equal(requiresReferenceConsent(legacy, "spark"), true);
    assert.equal(requiresReferenceConsent(legacy, "gemini"), false);
    assert.equal(hasNoCompanySearch(LISTING, "gemini"), true);
    assert.equal(hasNoCompanySearch(LISTING, "spark"), false);
    assert.equal(hasNoCompanySearch(LISTING, "none"), false);

    assert.equal(referenceConsentMode(LISTING, ["codex", "opencode"]), "ask");
    const partial: AuthorListing = { ...LISTING, reference_consent: { opencode: "always" } };
    assert.equal(referenceConsentMode(partial, ["codex", "opencode"]), "ask");
    const full: AuthorListing = { ...LISTING, reference_consent: { opencode: "always", codex: "always" } };
    assert.equal(referenceConsentMode(full, ["codex", "opencode"]), "always");
  });

  it("saves dropdown permission changes to /api/meetings/reference-consent", async () => {
    const calls: { path: string; body: unknown }[] = [];
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      calls.push({ path: new URL(url, "http://localhost").pathname, body: JSON.parse(String(init?.body ?? "{}")) });
      return Response.json({ ok: true, reference_consent: { codex: "always", opencode: "always" } });
    });
    await saveReferenceConsent(["codex", "opencode"], "always");
    assert.deepEqual(calls, [{
      path: "/api/meetings/reference-consent",
      body: { places: ["codex", "opencode"], mode: "always" },
    }]);
    assert.equal(referenceConsentMode(optionsStore.get().authorListing, ["codex", "opencode"]), "always");
  });
});

describe("reference consent 409 modal retry", () => {
  it("prompts on 409 reference-consent-required and retries with once, always, or without", async () => {
    for (const decision of ["once", "always", "without"] as const) {
      const seen: Record<string, unknown>[] = [];
      const reqPromise = postTranscribe(
        { session_id: "s1", dry_run: false },
        () => true,
        async (request) => {
          seen.push(structuredClone(request));
          if (!request.reference_consent) {
            throw new ApiError("확인 필요", 409, {
              ok: false,
              block: "reference-consent-required",
              places: ["codex", "opencode"],
              missing_places: ["codex", "opencode"],
              choice: "spark",
            });
          }
          return { ok: true, job_id: `job-${decision}` };
        },
      );
      const pending = await waitForConsentModal();
      assert.deepEqual(pending.places, ["codex", "opencode"]);
      pending.choose({ kind: "decide", decision, places: pending.places });
      const res = await reqPromise;
      assert.equal(res.job_id, `job-${decision}`);
      assert.deepEqual(seen[1].reference_consent, { decision, places: ["codex", "opencode"] });
    }
    assert.equal(referenceConsentMode(optionsStore.get().authorListing, ["codex", "opencode"]), "always");
  });

  it("throws ReferenceConsentCancelled when dismissed without a choice", async () => {
    const reqPromise = withReferenceConsent(async () => {
      throw new ApiError("확인 필요", 409, {
        ok: false,
        block: "reference-consent-required",
        places: ["codex"],
        missing_places: ["codex"],
        choice: "spark",
      });
    });
    const pending = await waitForConsentModal();
    pending.choose({ kind: "cancel" });
    await assert.rejects(reqPromise, ReferenceConsentCancelled);
  });
});
