export type SessionBlock = "recording" | "audio" | "text";

const RECHECK_MS = 1000;

export function sessionEnd(actions: {
  loggingOut: () => boolean;
  blocker: () => SessionBlock | null;
  cover: (blocker: SessionBlock | "checking" | null) => void;
  uncover: () => void;
  leave: () => void;
  every?: (fn: () => void) => () => void;
}) {
  const every = actions.every ?? ((fn) => {
    const timer = window.setInterval(fn, RECHECK_MS);
    return () => window.clearInterval(timer);
  });
  let stop: (() => void) | null = null;
  let ended = false;
  let checking = false;
  let left = false;
  const step = () => {
    if (!ended || left) return;
    let blocker: SessionBlock | null;
    try { blocker = actions.blocker(); } catch { blocker = "text"; }
    actions.cover(blocker);
    if (blocker) return;
    left = true;
    stop?.();
    actions.leave();
  };
  const signedOut = () => {
    if (ended || actions.loggingOut()) return;
    ended = true;
    step();
    if (!left) stop = every(step);
  };
  return {
    signedOut,
    checking() {
      if (ended || actions.loggingOut()) return;
      checking = true;
      actions.cover("checking");
    },
    signedIn(who: string, pageUser: string) {
      if (!pageUser) return;
      if (who !== pageUser) {
        signedOut();
        return;
      }
      if (left || (!ended && !checking)) return;
      ended = checking = false;
      stop?.();
      actions.uncover();
    },
  };
}
