import { deleteJSON, getJSON, postJSON } from "../../lib/api.ts";

export const MY_KEY_URL = "/api/my-key";

export type MyKeyStatus = {
  ok: boolean;
  supported: boolean;
  reason?: string;
  stored: boolean;
  voice: boolean;
  writes: boolean;
};

export type MyKeyInput = { key?: string; voice?: boolean; writes?: boolean };

export function keySavePayload(input: MyKeyInput): { key?: string; voice: boolean; writes: boolean } {
  const key = input.key?.trim() ?? "";
  return {
    ...(key ? { key } : {}),
    voice: input.voice === true,
    writes: input.writes !== false,
  };
}

export const readMyKey = () => getJSON<MyKeyStatus>(MY_KEY_URL);
export const saveMyKey = (input: MyKeyInput) => postJSON<MyKeyStatus>(MY_KEY_URL, keySavePayload(input));
export const deleteMyKey = () => deleteJSON<MyKeyStatus>(MY_KEY_URL, {}, "API 키를 지우지 못했습니다");
