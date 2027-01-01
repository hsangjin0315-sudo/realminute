export function holdDeleteLabel(busy: boolean, holding: boolean): string {
  if (busy) return "삭제 중…";
  if (holding) return "계속 누르세요";
  return "길게 눌러 삭제";
}

export function holdDeleteCancelNotice(cancelled: boolean, busy: boolean, holding: boolean): string {
  if (!cancelled || busy || holding) return "";
  return "삭제를 취소했습니다. 다시 삭제하려면 길게 누르세요.";
}
