import { test } from "node:test";
import assert from "node:assert/strict";
import { outbox } from "./outbox.ts";
import { logoutHandler } from "./logout.ts";

test("storage recovers after blocked, error, late open and unreadable count", async () => {
  let opens = 0, sent = 0, closed = 0, count = 1;
  const messages: string[] = [];
  const old = Object.getOwnPropertyDescriptor(globalThis, "indexedDB");
  const database = {
    close() { closed++; },
    transaction() {
      const tx = {
        objectStore: () => ({ count: () => ({ result: count }) }),
        onabort: () => {}, oncomplete: () => {},
      };
      queueMicrotask(() => count < 0 ? tx.onabort() : tx.oncomplete());
      return tx;
    },
  };
  let late!: () => void;
  Object.defineProperty(globalThis, "indexedDB", { configurable: true, value: {
    open() {
      const req = { result: database, onerror: () => {}, onblocked: () => {}, onsuccess: () => {} };
      const id = ++opens;
      if (id === 1) late = () => req.onsuccess();
      queueMicrotask(() => id === 1 ? req.onblocked() : id === 2 ? req.onerror() : req.onsuccess());
      return req;
    },
  } });
  try {
    const request = logoutHandler({
      work: () => ({ recording: false, pending: false }), safeToLeave: outbox.empty,
      warn: text => messages.push(text), cover: () => {}, send: () => { sent++; },
    });
    await request();
    await request();
    late();
    await request();
    count = -1;
    await request();
    assert.equal(sent, 0);
    count = 0;
    await request();
    assert.equal(sent, 1);
    assert.equal(opens, 3);
    assert.equal(closed, 1);
    assert.equal(messages[0], messages[1]);
    assert.equal(messages[0], messages[3]);
    assert.notEqual(messages[0], messages[2]);
  } finally {
    if (old) Object.defineProperty(globalThis, "indexedDB", old);
    else Reflect.deleteProperty(globalThis, "indexedDB");
  }
});
