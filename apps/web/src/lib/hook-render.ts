import * as React from "react";

type Deps = readonly unknown[] | undefined;

interface StateRec {
  kind: "state";
  value: unknown;
}

interface RefRec {
  kind: "ref";
  current: unknown;
}

interface MemoRec {
  kind: "memo";
  deps: Deps;
  value: unknown;
}

interface SyncRec {
  kind: "sync";
  snapshot: unknown;
  getSnapshot: () => unknown;
  unsubscribe: () => void;
}

interface EffectRec {
  kind: "effect";
  deps: Deps;
  cleanup: unknown;
}

type Rec = StateRec | RefRec | MemoRec | SyncRec | EffectRec;

function depsEqual(a: Deps, b: Deps): boolean {
  if (a === undefined || b === undefined) return false;
  if (a.length !== b.length) return false;
  for (let i = 0; i < a.length; i += 1) {
    if (!Object.is(a[i], b[i])) return false;
  }
  return true;
}

export interface HookHandle<P, T> {
  current: T;
  renders: number;
  update: (next: P) => void;
  runEffects: () => void;
  unmount: () => void;
}

export function renderHook<P, T>(fn: (props: P) => T, initial: P): HookHandle<P, T> {
  const internals = (React as unknown as {
    __CLIENT_INTERNALS_DO_NOT_USE_OR_WARN_USERS_THEY_CANNOT_UPGRADE: { H: unknown };
  }).__CLIENT_INTERNALS_DO_NOT_USE_OR_WARN_USERS_THEY_CANNOT_UPGRADE;
  const slots: Rec[] = [];
  let props = initial;
  let renders = 0;
  let current!: T;
  let dirty = false;
  let pending: (() => void)[] = [];
  let rendering = false;

  function render(): void {
    rendering = true;
    try {
      do {
        dirty = false;
        pending = [];
        let cursor = 0;
        const previous = internals.H;
        const take = (): { rec: Rec | undefined; index: number } => {
          const index = cursor;
          cursor += 1;
          return { rec: slots[index], index };
        };
        internals.H = {
          useState<U>(initialState: U | (() => U)) {
            const { rec, index } = take();
            if (!rec || rec.kind !== "state") {
              const value = typeof initialState === "function" ? (initialState as () => U)() : initialState;
              slots[index] = { kind: "state", value };
            }
            const slot = slots[index] as StateRec;
            const setState = (next: U | ((prev: U) => U)): void => {
              const value = typeof next === "function" ? (next as (prev: U) => U)(slot.value as U) : next;
              if (!Object.is(slot.value, value)) {
                slot.value = value;
                dirty = true;
              }
            };
            return [slot.value, setState];
          },
          useRef<U>(initialValue: U) {
            const { rec, index } = take();
            if (!rec || rec.kind !== "ref") slots[index] = { kind: "ref", current: initialValue };
            return slots[index] as { current: U };
          },
          useMemo<U>(factory: () => U, deps: Deps) {
            const { rec, index } = take();
            if (!rec || rec.kind !== "memo" || !depsEqual(rec.deps, deps)) {
              const value = factory();
              slots[index] = { kind: "memo", deps, value };
            }
            return (slots[index] as MemoRec).value as U;
          },
          useCallback<U>(fn: U, deps: Deps) {
            const { rec, index } = take();
            if (!rec || rec.kind !== "memo" || !depsEqual(rec.deps, deps)) {
              slots[index] = { kind: "memo", deps, value: fn };
            }
            return (slots[index] as MemoRec).value as U;
          },
          useEffect(create: () => void | (() => void), deps: Deps) {
            const { rec, index } = take();
            if (!rec || rec.kind !== "effect" || !depsEqual(rec.deps, deps)) {
              const old = rec && rec.kind === "effect" ? rec : undefined;
              pending.push(() => {
                if (typeof old?.cleanup === "function") (old.cleanup as () => void)();
                const cleanup = create();
                slots[index] = { kind: "effect", deps, cleanup };
              });
            }
          },
          useSyncExternalStore<U>(subscribe: (onChange: () => void) => () => void, getSnapshot: () => U) {
            const { rec, index } = take();
            if (!rec || rec.kind !== "sync") {
              const snapshot = getSnapshot();
              const slot: SyncRec = { kind: "sync", snapshot, getSnapshot, unsubscribe: () => {} };
              slot.unsubscribe = subscribe(() => {
                const next = slot.getSnapshot();
                if (!Object.is(next, slot.snapshot)) {
                  slot.snapshot = next;
                  if (!rendering) render();
                  else dirty = true;
                }
              });
              slots[index] = slot;
            } else {
              rec.getSnapshot = getSnapshot;
              const next = getSnapshot();
              if (!Object.is(next, rec.snapshot)) rec.snapshot = next;
            }
            return (slots[index] as SyncRec).snapshot as U;
          },
        };
        try {
          current = fn(props);
        } finally {
          internals.H = previous;
        }
        renders += 1;
        const run = pending;
        pending = [];
        for (const effect of run) effect();
      } while (dirty);
    } finally {
      rendering = false;
    }
  }

  render();

  return {
    get current() {
      return current;
    },
    get renders() {
      return renders;
    },
    update(next: P) {
      props = next;
      render();
    },
    runEffects() {
      render();
    },
    unmount() {
      for (const slot of slots) {
        if (slot.kind === "effect" && typeof slot.cleanup === "function") (slot.cleanup as () => void)();
        if (slot.kind === "sync") slot.unsubscribe();
      }
    },
  };
}
