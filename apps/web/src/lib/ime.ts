export function isImeComposing(e: { nativeEvent: { isComposing: boolean }; keyCode: number }): boolean {
  return e.nativeEvent.isComposing || e.keyCode === 229;
}
