type Focusable = { focus?: () => void; disabled?: boolean };

function lost(): boolean {
  try {
    const active = document.activeElement;
    return active == null || active === document.body;
  } catch {
    return false;
  }
}

export function focusSoon(get: () => Focusable | null | undefined, retries = 0, focused?: () => void, current: () => boolean = () => true): void {
  const attempt = (left: number) => {
    if (!current() || (typeof document !== "undefined" && !lost())) return;
    let el: Focusable | null | undefined;
    try {
      el = get();
      if (el && !el.disabled) {
        if (!current() || (typeof document !== "undefined" && !lost())) return;
        el.focus?.();
        focused?.();
        return;
      }
    } catch {}
    if (left > 0 && typeof window !== "undefined" && (!el || el.disabled)) window.setTimeout(() => attempt(left - 1), 50);
  };
  attempt(retries);
}

export function refocusIfLost(get: () => Focusable | null | undefined, retries = 0, current: () => boolean = () => true): void {
  if (typeof document === "undefined") return;
  if (!lost()) return;
  focusSoon(get, retries, undefined, current);
}

export function focusFirstIn(get: () => { querySelector?: (selectors: string) => Focusable | null } | null | undefined): void {
  let first: Focusable | null | undefined;
  try {
    first = get()?.querySelector?.("a[href], button:not([disabled]), select, input, [tabindex]");
  } catch {
    return;
  }
  if (first && !first.disabled) {
    try {
      first.focus?.();
    } catch {}
  }
}
