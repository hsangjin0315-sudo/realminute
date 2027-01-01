import type { OutJob } from "./outbox.ts";

export function storeJobsIn(jobs: () => Map<string, OutJob>): void {
  const database = {
    close() {},
    transaction() {
      const tx = {
        objectStore: () => ({ getAll: () => ({ result: [...jobs().values()].map((j) => structuredClone(j)) }) }),
        oncomplete: () => {},
      };
      queueMicrotask(() => tx.oncomplete());
      return tx;
    },
  };
  Object.defineProperty(globalThis, "indexedDB", { configurable: true, value: {
    open() {
      const req = { result: database, onsuccess: () => {} };
      queueMicrotask(() => req.onsuccess());
      return req;
    },
  } });
}
