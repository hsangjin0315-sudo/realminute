import { pageFetch } from "../../lib/csrf.ts";
type Store = {
  prepare?: (key: string, value: string) => Promise<string>;
  commit?: (token: string) => Promise<void>;
  cancel?: (token: string) => Promise<void>;
  lock?: () => void;
  keys: () => string[] | Promise<string[]>;
  read: (key: string) => string | null | undefined | Promise<string>;
  write: (key: string, value: string) => unknown;
};
type Identity = () => Promise<string>;
const empty = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855";
const fail = () => new Error("개인 기기와 로그인 계정을 다시 확인해 주세요.");
const utf = new TextEncoder();
export async function owner(identity: Identity) {
  const value = await identity();
  if (typeof value !== "string" || !/^[a-f0-9]{64}$/.test(value) || value === empty) throw fail();
  return value;
}
export async function signedIn() {
  const r = await pageFetch("/api/meetings/device-profile", {
    cache: "no-store",
    redirect: "error",
    signal: AbortSignal.timeout(5000),
  });
  if (!r.ok) throw fail();
  return owner(async () => (await r.json()).principal);
}
async function key(phrase: string, salt: Uint8Array<ArrayBuffer>) {
  if (phrase.length < 12) throw new Error("양식 암호를 12자 이상 입력해 주세요.");
  const material = await crypto.subtle.importKey("raw", utf.encode(phrase), "PBKDF2", false, ["deriveKey"]);
  return crypto.subtle.deriveKey(
    { name: "PBKDF2", hash: "SHA-256", salt, iterations: 600000 },
    material,
    { name: "AES-GCM", length: 256 },
    false,
    ["encrypt", "decrypt"],
  );
}
function encode(bytes: Uint8Array) {
  let s = "";
  for (let i = 0; i < bytes.length; i += 8192) s += String.fromCharCode(...bytes.subarray(i, i + 8192));
  return btoa(s);
}
function decode(s: string) {
  return Uint8Array.from(atob(s), (c) => c.charCodeAt(0));
}
export const browserStore: Store = {
  keys: () => Object.keys(localStorage),
  read: (k) => localStorage.getItem(k),
  write: (k, v) => localStorage.setItem(k, v),
};
export const privateForms = (globalThis as typeof globalThis & {
  privateForms?: Store & { enabled: boolean };
}).privateForms;
export function savedListMessage(afterSave: boolean, loaded: boolean) {
  if (loaded) return afterSave ? "양식을 저장했습니다." : "저장한 양식 목록을 불러왔습니다.";
  return afterSave
    ? "양식을 저장했습니다. 목록을 불러오지 못했습니다. 목록을 새로고침해 주세요."
    : "목록을 불러오지 못했습니다. 목록을 새로고침해 주세요.";
}
export function vault(store: Store, identity: Identity, active: () => boolean) {
  let account = "";
  let generation = 0;
  function lock() {
    account = "";
    generation++;
    store.lock?.();
  }
  async function check(epoch: number) {
    if (!account || !active() || epoch !== generation) throw fail();
    const live = await owner(identity).catch(() => null);
    if (!active() || epoch !== generation) throw fail();
    if (live !== account) {
      lock();
      throw fail();
    }
    return "minutes-forms/2/" + account + "/";
  }
  return {
    lock,
    async unlock() {
      lock();
      const epoch = generation;
      const live = await owner(identity);
      if (!active() || epoch !== generation) throw fail();
      account = live;
    },
    async list() {
      if (!account) return [];
      const epoch = generation;
      const prefix = await check(epoch);
      const keys = await store.keys();
      await check(epoch);
      if (epoch !== generation || !active()) throw fail();
      return keys
        .filter((k) => k.startsWith(prefix))
        .map((k) => k.slice(prefix.length))
        .sort()
        .reverse();
    },
    async put(content: string, phrase: string) {
      const epoch = generation;
      const prefix = await check(epoch);
      const id = new Date().toISOString() + "-" + crypto.randomUUID();
      const address = prefix + id;
      const salt = crypto.getRandomValues(new Uint8Array(16));
      const iv = crypto.getRandomValues(new Uint8Array(12));
      const data = await crypto.subtle.encrypt(
        { name: "AES-GCM", iv, additionalData: utf.encode(address) },
        await key(phrase, salt),
        utf.encode(content),
      );
      const record = JSON.stringify([encode(salt), encode(iv), encode(new Uint8Array(data))]);
      await check(epoch);
      if (epoch !== generation || !active()) throw fail();
      if (store.prepare && store.commit && store.cancel) {
        const token = await store.prepare(address, record);
        try {
          await check(epoch);
          if (epoch !== generation || !active()) throw fail();
          await store.commit(token);
        } catch (error) {
          await store.cancel(token).catch(() => {});
          throw error;
        }
        return id;
      }
      await store.write(address, record);
      await check(epoch);
      return id;
    },
    async get(id: string, phrase: string) {
      const epoch = generation;
      const address = (await check(epoch)) + id;
      const record = await store.read(address);
      if (!record) throw fail();
      const [salt, iv, data] = JSON.parse(record).map(decode);
      const content = await crypto.subtle
        .decrypt({ name: "AES-GCM", iv, additionalData: utf.encode(address) }, await key(phrase, salt), data)
        .catch(() => {
          throw new Error("양식 암호 또는 파일을 확인해 주세요.");
        });
      await check(epoch);
      if (epoch !== generation || !active()) throw fail();
      return new TextDecoder().decode(content);
    },
  };
}
