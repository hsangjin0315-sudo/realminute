export function isInlineShortGate(inlineGateVisible: boolean, mode: string, shortOrigin: string,
  pendingSessionId: string | null | undefined, recordingSid: string | null, docAwaiting: boolean): boolean {
  if (!inlineGateVisible) return false;
  if (docAwaiting) return false;
  if (mode !== "short-gate") return false;
  return (pendingSessionId ?? null) === (shortOrigin === "upload" ? null : recordingSid);
}
