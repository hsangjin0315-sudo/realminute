import { pageFetch } from "./csrf.ts";
import { getNativeBridge } from "./native-bridge.ts";

export function restoreProgress(status: Pick<HTMLElement, "textContent">) {
  status.textContent = "로그아웃하고 있습니다.";
}

export async function signOutInApp(app: { logout(): Promise<boolean> }, csrf: string): Promise<void> {
  try {
    await pageFetch(csrf ? "/logout" : "/cdn-cgi/access/logout", {
      method: csrf ? "POST" : "GET",
      body: csrf ? new URLSearchParams({ csrf }) : undefined,
      redirect: "manual",
      signal: AbortSignal.timeout(5000),
    });
  } catch {
  }
  if (!await app.logout()) throw new Error("app logout failed");
}

export function logoutHandler(actions: {
  safeToLeave?: () => Promise<boolean | undefined>;
  work: () => { recording: boolean; pending: boolean };
  warn: (message: string) => void;
  cover: () => void;
  uncover?: () => void;
  send: () => unknown;
}) {
  let busy = false;
  let covered = false;
  return async (endSession?: () => Promise<void>) => {
    if (busy) return;
    const { recording, pending } = actions.work();
    if (recording) return actions.warn("녹음을 마친 뒤 로그아웃하세요.");
    if (pending) return actions.warn("편집과 저장을 마친 뒤 로그아웃하세요.");
    busy = true;
    void getNativeBridge()?.withholdOfflineShell();
    if (covered) actions.cover();
    if (actions.safeToLeave) {
      const empty = await actions.safeToLeave().catch(() => undefined);
      const current = actions.work();
      if (!empty || current.recording || current.pending) {
        busy = false;
        if (empty === undefined) return actions.warn("기기 저장소를 읽지 못했습니다. 다른 창을 닫고 다시 시도하세요.");
        return actions.warn("녹음과 저장을 마치고 이 기기에 남은 작업을 확인하세요.");
      }
    }
    if (!covered) actions.cover();
    covered = true;
    if (endSession) {
      try {
        await endSession();
      } catch (error) {
        busy = false;
        covered = false;
        actions.uncover?.();
        throw error;
      }
    }
    try {
      await actions.send();
    } catch {
      busy = false;
      actions.warn("로그아웃 요청을 보내지 못했습니다. 다시 시도하세요.");
    }
  };
}
