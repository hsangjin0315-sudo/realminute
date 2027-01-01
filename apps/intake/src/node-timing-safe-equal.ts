// Node 시험 전용: Workers 확장인 crypto.subtle.timingSafeEqual 을 채운다.
import { timingSafeEqual } from "node:crypto";

Object.assign(crypto.subtle, {
  timingSafeEqual: (a: ArrayBuffer, b: ArrayBuffer) => timingSafeEqual(new Uint8Array(a), new Uint8Array(b)),
});
