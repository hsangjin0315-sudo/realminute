// 작은 외부 상태 저장소. 동작 로직(녹음·작업 폴링 등)은 React 밖의 평범한 모듈이
// 이 저장소를 고치고, 화면은 useStore로 구독만 한다. 옛 화면의 모듈 변수
// 구조를 그대로 옮기기 쉽게 하려는 선택이다.
import { useCallback, useRef, useSyncExternalStore } from "react";

export interface Store<T> {
  get(): T;
  set(patch: Partial<T> | ((s: T) => Partial<T>)): void;
  subscribe(fn: () => void): () => void;
}

export function valueEqual(a: unknown, b: unknown): boolean {
  if (Object.is(a, b)) return true;
  if (Array.isArray(a) && Array.isArray(b)) {
    if (a.length !== b.length) return false;
    for (let i = 0; i < a.length; i += 1) {
      if (!Object.is(a[i], b[i])) return false;
    }
    return true;
  }
  return false;
}

export function createStore<T extends object>(initial: T): Store<T> {
  let state = initial;
  const subs = new Set<() => void>();
  return {
    get: () => state,
    set(patch) {
      const next = typeof patch === "function" ? patch(state) : patch;
      const keys = Object.keys(next) as (keyof T)[];
      if (keys.length === 0) return;
      let changed = false;
      for (const key of keys) {
        if (!valueEqual(state[key], next[key])) {
          changed = true;
          break;
        }
      }
      if (!changed) return;
      state = { ...state, ...next };
      for (const fn of subs) fn();
    },
    subscribe(fn) {
      subs.add(fn);
      return () => subs.delete(fn);
    },
  };
}

export interface MeetingScope<T> {
  active(): boolean;
  set(patch: Partial<T> | ((s: T) => Partial<T>)): void;
}

export function meetingScope<T extends { sid: string | null }>(store: Store<T>, sid: string): MeetingScope<T> {
  const active = () => store.get().sid === sid;
  return {
    active,
    set(patch) {
      if (active()) store.set(patch);
    },
  };
}

export function useStore<T extends object>(store: Store<T>): T;
export function useStore<T extends object, S>(store: Store<T>, selector: (s: T) => S): S;
export function useStore<T extends object, S>(store: Store<T>, selector?: (s: T) => S): T | S {
  const selectorRef = useRef(selector);
  selectorRef.current = selector;
  const cacheRef = useRef<{ selected: S } | null>(null);
  const getSnapshot = useCallback(() => {
    const state = store.get();
    const select = selectorRef.current;
    if (!select) return state as unknown as S;
    const selected = select(state);
    const prev = cacheRef.current;
    if (prev && valueEqual(prev.selected, selected)) return prev.selected;
    cacheRef.current = { selected };
    return selected;
  }, [store]);
  return useSyncExternalStore(store.subscribe, getSnapshot, getSnapshot);
}
