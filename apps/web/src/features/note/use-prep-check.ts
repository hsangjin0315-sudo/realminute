import { useLayoutEffect, useRef, useState } from "react";
import { pageAccountBlocked } from "../../lib/csrf.ts";
import { invalidateHistory, meetingHistory } from "../../lib/meeting-history.ts";
import { useStore } from "../../lib/store.ts";
import { applyCheckedInfo } from "./note-store.ts";
import { prepRecommendationsFailure } from "./prep-recommendations.ts";

export function usePrepCheck(draft: string, disabled: boolean) {
  const { revision, signedOut } = useStore(meetingHistory);
  const pending = useRef<AbortController | null>(null);
  const [checking, setChecking] = useState(false);
  const [error, setError] = useState("");

  useLayoutEffect(() => {
    setChecking(false);
    setError("");
    return () => {
      pending.current?.abort();
      pending.current = null;
    };
  }, [draft, disabled, revision]);

  const current = () => !signedOut && !pageAccountBlocked() && meetingHistory.get().revision === revision;
  async function verifyAndApply(check: (signal: AbortSignal) => Promise<boolean>, apply: () => void) {
    if (disabled || pending.current || !current()) return;
    const controller = new AbortController();
    pending.current = controller;
    const timeout = window.setTimeout(() => controller.abort(), 10_000);
    setChecking(true);
    setError("");
    try {
      await applyCheckedInfo(check(controller.signal).then(allowed => {
        if (!allowed && pending.current === controller && current()) invalidateHistory();
        return allowed;
      }), () => {
        if (!controller.signal.aborted && current()) apply();
      });
    } catch (err) {
      if (pending.current === controller && current()) setError(prepRecommendationsFailure(err));
    } finally {
      window.clearTimeout(timeout);
      if (pending.current === controller) {
        pending.current = null;
        setChecking(false);
      }
    }
  }
  return { revision, signedOut, current, checking, error, clearError: () => setError(""), verifyAndApply };
}
