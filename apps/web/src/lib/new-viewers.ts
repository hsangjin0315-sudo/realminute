import { ApiError } from "./api.ts";
import { askConfirm } from "./confirm.ts";

export const isNewViewersError = (err: unknown): boolean => err instanceof ApiError && err.data?.block === "new_viewers";

export function confirmNewViewers(change: "move" | "share"): Promise<boolean> {
  return askConfirm({
    title: change === "move" ? "프로젝트를 바꿀까요?" : "이 회의를 공유할까요?",
    description: "이전 회의록을 참고해 쓴 회의록입니다. 새로 보게 되는 사람은 참고한 회의를 볼 수 없더라도 여기 옮겨진 내용을 볼 수 있습니다.",
    confirmLabel: change === "move" ? "바꾸기" : "공유",
  });
}
