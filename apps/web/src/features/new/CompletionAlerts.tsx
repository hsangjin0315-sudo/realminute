import { useEffect, useState } from "react";
import { alertsEnabled, alertsMessageStale, completionCoverageLine, setAlerts } from "../../lib/completion-alerts.ts";
import { NoticeClose } from "../../ui/status.tsx";
export function CompletionAlerts() {
  const [enabled, setEnabled] = useState(alertsEnabled);
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    const recheck = () => {
      setEnabled(alertsEnabled());
      setMessage((prev) => (prev && alertsMessageStale(prev) ? "" : prev));
    };
    document.addEventListener("visibilitychange", recheck);
    window.addEventListener("focus", recheck);
    return () => {
      document.removeEventListener("visibilitychange", recheck);
      window.removeEventListener("focus", recheck);
    };
  }, []);
  return <div className="mb-3 flex flex-wrap items-center gap-2 text-(length:--rm-size-label) text-fg-muted">
    <button type="button" className="min-h-8 underline max-sm:min-h-11" aria-pressed={enabled} disabled={busy} onClick={async () => {
      setBusy(true);
      try { setMessage(await setAlerts(!enabled)); setEnabled(alertsEnabled()); } finally { setBusy(false); }
    }}>{enabled ? "작업 알림 끄기" : "작업 알림 켜기"}</button>
    <span>{completionCoverageLine()}</span>
    {message ? <span role="status">{message}</span> : null}
    {message ? <NoticeClose onClose={() => setMessage("")} /> : null}
  </div>;
}
