const PULL_PX = 72;

interface Pulled { scrollTop: number }

export function pullGesture(onArmed: (armed: boolean) => void) {
  let from: number | null = null;
  let armed = false;
  const set = (next: boolean) => {
    if (next !== armed) onArmed(armed = next);
  };
  return {
    start(y: number, list: Pulled) {
      from = list.scrollTop <= 0 ? y : null;
      set(false);
    },
    move(y: number, list: Pulled) {
      if (from !== null) set(list.scrollTop <= 0 && y - from >= PULL_PX);
    },
    end(): boolean {
      const fire = armed;
      from = null;
      set(false);
      return fire;
    },
    cancel() {
      from = null;
      set(false);
    },
  };
}
