import { errMsg, getJSON, postJSON } from "../../lib/api.ts";
import { config } from "../../lib/config.ts";
import { outbox } from "../../lib/outbox.ts";
import { createStore } from "../../lib/store.ts";
import { hasStoredNote } from "../note/local-note.ts";

const ACCESS_API = "/api/access";

export const PHONE_LINK_CLOSED_REASON =
  "이 창에서는 QR 코드를 발급할 수 없습니다. 개인용 앱에서 「휴대폰 연결」을 확인하세요.";

export const ADMIN_FIELDS = [
  { key: "email", label: "이메일", type: "email", autoComplete: "username" },
  { key: "name", label: "이름", type: "text", autoComplete: "name" },
  { key: "password", label: "비밀번호 (12자 이상)", type: "password", autoComplete: "new-password" },
] as const;
export type AdminDraft = Record<(typeof ADMIN_FIELDS)[number]["key"], string>;

export interface AccessState {
  accounts: boolean;
  public_url: string;
  command: string;
  paired_phones: boolean;
}

interface RemoteAccess {
  state: AccessState | null;
  recoveryCode: string;
  resetCommand: string;
  busy: boolean;
  error: string;
  status: string;
}

const EMPTY: RemoteAccess = { state: null, recoveryCode: "", resetCommand: "", busy: false, error: "", status: "" };
export const remoteAccessStore = createStore<RemoteAccess>(EMPTY);
const set = remoteAccessStore.set;

type Answer = Partial<AccessState> & { recovery_code?: string; reset_command?: string; key_warning?: string };

const isState = (a: Answer): a is Answer & AccessState =>
  typeof a.accounts === "boolean" && typeof a.public_url === "string"
  && typeof a.command === "string" && typeof a.paired_phones === "boolean";

async function request(send: () => Promise<Answer>, done = ""): Promise<boolean> {
  if (remoteAccessStore.get().busy) return false;
  set({ busy: true, error: "", status: "" });
  try {
    const answer = await send();
    if (isState(answer)) config.publicOrigin = answer.public_url;
    set({
      ...(isState(answer) ? { state: answer } : {}),
      ...(answer.recovery_code ? { recoveryCode: answer.recovery_code } : {}),
      ...(answer.reset_command ? { resetCommand: answer.reset_command } : {}),
      status: answer.key_warning || done,
    });
    return true;
  } catch (err) {
    set({ error: errMsg(err) });
    return false;
  } finally {
    set({ busy: false });
  }
}

export function openRemoteAccess(): Promise<boolean> {
  set(EMPTY);
  return request(() => getJSON<Answer>(ACCESS_API));
}

export async function reasonToKeepSignInOff(recording: boolean): Promise<string> {
  if (recording) return "녹음 중에는 켤 수 없습니다. 녹음을 마친 뒤 다시 시도하세요.";
  const waiting = await outbox.waiting();
  if (waiting === "unreadable") return "이 기기에 남은 녹음이 있는지 확인하지 못했습니다. 창을 닫고 다시 연 뒤 시도하세요.";
  if (waiting === "some") return "아직 보내지 않은 녹음이 있습니다. 모두 보낸 뒤 다시 시도하세요.";
  if (hasStoredNote()) return "이 기기에 작성 중인 노트가 있습니다. 회의에 저장하거나 지운 뒤 다시 시도하세요.";
  return "";
}

export async function createAdmin(draft: AdminDraft, recording: boolean): Promise<boolean> {
  const reason = await reasonToKeepSignInOff(recording);
  if (reason) {
    set({ error: reason });
    return false;
  }
  return request(() => postJSON<Answer>(ACCESS_API, { action: "admin", ...draft }));
}

export const saveAddress = (url: string) =>
  request(() => postJSON<Answer>(ACCESS_API, { action: "address", url }), "접속 주소를 저장했습니다. 앱을 다시 시작하면 적용이 끝납니다.");
export const turnAccessOff = () =>
  request(() => postJSON<Answer>(ACCESS_API, { action: "off" }), "웹 접속을 껐습니다. 앱을 다시 시작하면 적용이 끝납니다. 휴대폰 등록은 유지됩니다.");
export const checkAccess = () =>
  request(() => postJSON<Answer>(ACCESS_API, { action: "check" }), "접속 주소로 연결됩니다.");
export const newRecoveryCode = () => request(() => postJSON<Answer>(ACCESS_API, { action: "recovery" }));

export async function restartApp(): Promise<void> {
  if (remoteAccessStore.get().state?.accounts
      && !(await request(() => postJSON<Answer>(ACCESS_API, { action: "restart" })))) return;
  const result = await window.realminuteDesktop?.restart?.();
  if (!result?.ok) set({ error: "앱을 다시 시작하지 못했습니다. 창을 닫고 앱을 다시 여세요." });
}
