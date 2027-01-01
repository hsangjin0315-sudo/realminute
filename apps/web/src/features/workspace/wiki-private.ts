import { errMsg, postJSON } from "../../lib/api.ts";
import { askConfirm } from "../../lib/confirm.ts";
import { createStore, meetingScope } from "../../lib/store.ts";
import { toast } from "../../lib/toast.ts";
import type { Session } from "../../types.ts";

export interface WikiPrivate {
  sid: string | null;
  project: string | null;
  refused: boolean;
  leftover: boolean;
  canWithdraw: boolean;
  busy: boolean;
  error: string;
  documents: string[];
}

const blank = (sid: string | null): WikiPrivate =>
  ({ sid, project: null, refused: false, leftover: false, canWithdraw: false, busy: false, error: "", documents: [] });

export const wikiPrivateStore = createStore<WikiPrivate>(blank(null));

function scopeFor(sid: string) {
  if (wikiPrivateStore.get().sid !== sid) wikiPrivateStore.set(blank(sid));
  return meetingScope(wikiPrivateStore, sid);
}

export function wikiPrivateRead(sid: string, data: Record<string, unknown>): void {
  const documents = Array.isArray(data.leftover_documents) ? data.leftover_documents.map(String) : [];
  scopeFor(sid).set({ leftover: data.private_leftover === true, canWithdraw: data.withdraw_button === true, documents });
}

export function wikiPrivateRefused(sid: string): void {
  scopeFor(sid).set({ refused: true, error: "" });
}

export function wikiPrivateProjectChanged(sid: string, project: string): boolean {
  const scope = scopeFor(sid);
  const seen = wikiPrivateStore.get().project;
  if (seen === project) return false;
  scope.set(seen === null ? { project } : { project, refused: false, error: "" });
  return seen !== null;
}

export interface WikiPrivateView {
  title: string;
  desc: string;
  button: string | null;
}

const BY_HAND = "위키에서 직접 지우거나 운영자에게 지워 달라고 해 주세요. 직접 지운 것은 앱이 확인하지 못해 이 안내가 남을 수 있습니다.";

export function wikiPrivateView(s: WikiPrivate): WikiPrivateView | null {
  if (s.leftover) {
    return {
      title: "비공개 회의인데 위키에 문서가 남아 있을 수 있습니다.",
      desc: s.canWithdraw ? BY_HAND : `${BY_HAND} 회의를 준비한 사람이나 관리자에게도 알려 주세요.`,
      button: s.canWithdraw ? "위키에서 내리기" : null,
    };
  }
  if (s.refused) {
    return {
      title: "이 회의록은 위키에 올라가 있어 그냥 비공개로 바꿀 수 없습니다.",
      desc: "아직 비공개가 아닙니다.",
      button: "위키에서 내리고 비공개로 바꾸기",
    };
  }
  if (s.canWithdraw) {
    return { title: "이 회의록은 위키에 올라가 있습니다.", desc: "", button: "위키에서 내리고 비공개로 바꾸기" };
  }
  return null;
}

const KEPT = "위키에서 고친 내용은 이 회의에 보관합니다. 위키의 변경 이력이나 다른 사람이 베껴 간 글은 남을 수 있습니다.";

export async function withdrawFromWiki(sid: string, done: (session: Session | undefined) => void): Promise<void> {
  const scope = scopeFor(sid);
  const before = wikiPrivateStore.get();
  if (before.busy) return;
  const leftover = before.leftover;
  const ok = await askConfirm(leftover
    ? { title: "위키에서 내릴까요?", description: `위키 문서를 내립니다. ${KEPT}`, confirmLabel: "위키에서 내리기", danger: true }
    : {
      title: "위키에서 내리고 비공개로 바꿀까요?",
      description: `위키 문서를 내리고 비공개로 바꿉니다. 내리지 못해도 비공개로 바꾸며, 그때는 위키에 문서가 남습니다. ${KEPT}`,
      confirmLabel: "내리고 비공개", danger: true,
    });
  if (!ok || !scope.active() || wikiPrivateStore.get().busy) return;
  scope.set({ busy: true, error: "" });
  try {
    const data = await postJSON<{ made_private?: boolean; remaining?: boolean; documents?: string[]; session?: Session }>(
      "/api/meetings/wiki/withdraw", { session_id: sid });
    if (data.remaining) {
      toast(data.made_private ? "비공개로 바꿨습니다. 위키에 문서가 남아 있습니다." : "위키에서 내리지 못했습니다. 문서가 남아 있습니다.", "warn");
      scope.set({ refused: false, leftover: true, documents: data.documents ?? [] });
    } else {
      toast(data.made_private ? "위키에서 내리고 비공개로 바꿨습니다." : "위키에서 내렸습니다.", "ok");
      scope.set({ refused: false, leftover: false, canWithdraw: false, documents: [] });
    }
    done(data.session);
  } catch (err) {
    scope.set({ error: errMsg(err) });
  } finally {
    scope.set({ busy: false });
  }
}
