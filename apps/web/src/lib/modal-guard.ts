export function modalDialogOpen(): boolean {
  try {
    if (typeof document === "undefined" || typeof document.querySelector !== "function") return false;
    return !!document.querySelector('[role="dialog"], [role="alertdialog"]');
  } catch {
    return false;
  }
}

export function editableEventTarget(target: EventTarget | null | undefined): boolean {
  try {
    if (typeof HTMLElement === "undefined" || !(target instanceof HTMLElement)) return false;
    if (typeof HTMLInputElement !== "undefined" && target instanceof HTMLInputElement) return true;
    if (typeof HTMLTextAreaElement !== "undefined" && target instanceof HTMLTextAreaElement) return true;
    return target.isContentEditable;
  } catch {
    return false;
  }
}

export function guardBackgroundInput(ev: Event): void {
  try {
    if (ev.type !== "beforeinput") return;
    if (!modalDialogOpen()) return;
    if (!editableEventTarget(ev.target)) ev.preventDefault();
  } catch {
    return;
  }
}
