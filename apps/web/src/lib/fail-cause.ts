/** Short failure text for a meeting: the server's cause + next action, raw detail kept apart. */
export interface FailFields {
  phase?: string;
  action_detail?: string;
  fail_cause?: string;
  fail_hint?: string;
  fail_detail?: string;
}

export function failureText(r: FailFields | null | undefined): { line: string; detail: string } | null {
  if (!r || r.phase !== "minutes_failed" || !r.fail_cause) return null;
  return {
    line: [r.fail_cause, r.fail_hint || "회의록 탭의 「다시 작성」으로 재시도해 주세요."].filter(Boolean).join(" "),
    detail: r.fail_detail ?? "",
  };
}
