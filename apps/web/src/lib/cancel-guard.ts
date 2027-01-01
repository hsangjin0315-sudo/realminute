// 「작업 취소」 연타·늦은 상태 응답 방어 (#306). 순수 로직이라 화면 없이 시험한다.
import { CANCELLABLE_STAGES } from "./policy.ts";

/** 취소가 성공한 직후 이 시간 안에 도착하는 "취소 버튼이 보이는" 단계는 취소 전에 보낸 늦은 응답으로 보고 무시한다. */
export const CANCEL_QUIET_MS = 3000;

export interface CancelGuard {
  /** 취소 요청을 시작해도 되면 true. 이미 보내는 중이면 false(연타). */
  begin(): boolean;
  /** 요청이 끝났다. 성공이면 잠시 늦은 "취소 버튼이 보이는" 응답을 무시한다. */
  end(ok: boolean): void;
  /** 보내는 중인지. */
  busy(): boolean;
  /** 이 단계 응답을 무시할지: 취소 성공 직후의 늦은 "취소 버튼이 보이는" 응답이면 true. */
  shouldIgnoreStage(stage: string | null | undefined): boolean;
}

export function createCancelGuard(now: () => number = Date.now, quietMs = CANCEL_QUIET_MS): CancelGuard {
  let inFlight = false;
  let quietUntil = 0;
  return {
    begin() {
      if (inFlight) return false;
      inFlight = true;
      return true;
    },
    end(ok) {
      inFlight = false;
      if (ok) quietUntil = now() + quietMs;
    },
    busy: () => inFlight,
    shouldIgnoreStage(stage) {
      return now() < quietUntil && CANCELLABLE_STAGES.has(stage ?? "");
    },
  };
}

/** 두 취소 버튼(작업공간·도크)이 같은 작업을 겹쳐 취소하지 않도록 하나를 공유한다. */
export const cancelGuard = createCancelGuard();
