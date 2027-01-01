// 클라우드 녹음의 10초 묶음 전송 규칙(순수 함수). 녹음·IndexedDB 저장은 1초 조각 그대로 두고 보내는 단위만 묶는다.

/** 한 번에 보내는 조각 수(= 10초분). 묶음이 이만큼 쌓이면 바로 보낸다. */
export const BUNDLE_CHUNKS = 10;
/** 가장 오래 기다린 조각이 이만큼(ms) 묶음을 못 채우면 있는 만큼 보낸다. */
export const BUNDLE_MS = 10_000;

/** 줄 앞에서 보낼 묶음을 꺼낸다. 아직 때가 아니면 빈 배열. flush(마침·취소·이어 보내기)면 모자라도 내보낸다.
 *  조각의 at(줄에 들어온 시각, ms)이 없으면 now로 찍는다. */
export function takeBundle<T extends { at?: number }>(queue: T[], now: number, flush: boolean): T[] {
  for (const it of queue) it.at ??= now;
  if (queue.length === 0) return [];
  if (!flush && queue.length < BUNDLE_CHUNKS && now - (queue[0].at as number) < BUNDLE_MS) return [];
  return queue.splice(0, BUNDLE_CHUNKS);
}

/** 가장 오래 기다린 조각이 묶음 때가 될 때까지 남은 ms. 줄이 비면 null. */
export function bundleWaitMs(queue: { at?: number }[], now: number): number | null {
  if (queue.length === 0) return null;
  return Math.max(0, (queue[0].at ?? now) + BUNDLE_MS - now);
}
