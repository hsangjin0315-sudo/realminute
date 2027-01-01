// 선택한 회의 화면의 보기 상태: 폰의 전환 단추(회의록·녹취·메모·대화), PC 오른쪽 칸(녹취|메모|대화),
// 머리글 메뉴가 여는 대화상자. 회의가 바뀌면 처음 상태로 돌아간다.
import { createStore, useStore } from "../../lib/store.ts";
import { useSyncExternalStore } from "react";

export type ReviewTab = "doc" | "transcript" | "memo" | "chat";
export type SideView = "transcript" | "memo" | "chat";
export type ReviewDialog = "retranscribe" | null;

export interface ReviewUi {
  sid: string | null;
  tab: ReviewTab;
  /** 사람이 오른쪽 칸을 직접 골랐는가. 아니면 일하는 중·질문 대기일 때 대화, 그 밖엔 녹취가 기본이다. */
  side: SideView | null;
  dialog: ReviewDialog;
}

const initial = (sid: string | null): ReviewUi => ({ sid, tab: "doc", side: null, dialog: null });

export const reviewUi = createStore<ReviewUi>(initial(null));

export function useReviewUi(): ReviewUi {
  return useStore(reviewUi);
}

/** 회의가 바뀌면 보기 상태를 처음으로. 같은 회의면 그대로. */
export function resetReviewFor(sid: string | null): void {
  if (reviewUi.get().sid !== sid) reviewUi.set(initial(sid));
}

export const setTab = (tab: ReviewTab) => reviewUi.set({ tab });
export const setSide = (side: SideView) => {
  reviewUi.set({ side });
  if (side === "chat") revealWorkspace();
};
export const openDialog = (dialog: ReviewDialog) => reviewUi.set({ dialog });
export const closeDialog = () => reviewUi.set({ dialog: null });

/** 기본 오른쪽 칸: 사람이 고르지 않았으면 일하는 중·질문 대기 때 대화, 아니면 녹취. */
export function effectiveSide(side: SideView | null, busy: boolean): SideView {
  return side ?? (busy ? "chat" : "transcript");
}

/** 작업공간 맨 위가 화면에 오게 한다. 오른쪽 칸은 화면에 붙어 있어, 머리글이 보이는 위치에서는 아래쪽(입력칸)이 재생 막대에 가려진다. */
export function revealWorkspace(): void {
  document.getElementById("mtg-workspace-past")?.scrollIntoView({ block: "start" });
}

/** 「답하러 가기」: 어디서든 대화 칸으로 데려가 첫 입력칸에 포커스. */
export function goAnswer(): void {
  reviewUi.set({ tab: "chat", side: "chat" });
  window.setTimeout(() => {
    revealWorkspace();
    const field = document.querySelector<HTMLElement>("#mtg-workspace-past aside input:not([disabled]), #mtg-workspace-past aside textarea:not([disabled])");
    field?.focus();
  }, 50);
}

const DESKTOP = "(min-width: 1024px)";
const subscribeDesktop = (fn: () => void) => {
  const mq = window.matchMedia(DESKTOP);
  mq.addEventListener("change", fn);
  return () => mq.removeEventListener("change", fn);
};
/** lg(1024px) 이상인가. 화면 배치(두 칸 / 전환 단추)를 정하는 기준과 같다. */
export function useDesktop(): boolean {
  return useSyncExternalStore(subscribeDesktop, () => window.matchMedia(DESKTOP).matches, () => true);
}
