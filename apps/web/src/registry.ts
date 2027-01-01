// 기능 묶음 사이의 호출 약속. 옛 화면은 한 파일의 모듈 변수라 서로 바로 불렀다
// (wsPast.bind, refreshSessions, openDeleteDialog 등). 여기서는 각 묶음이 시작할 때
// 자기 구현을 reg에 꽂고, 다른 묶음은 reg를 통해서만 부른다. 순환 import를 피하려는 장치다.
import type { WorkInfo } from "./lib/policy.ts";
import type { Stage } from "./types.ts";
import type { DeviceMeeting } from "./features/note/device.ts";
import type { StampClock } from "./features/note/memo-core.ts";

export interface WorkspaceCtl {
  sid(): string | null;
  /** 같은 sid면 무시. 다른 sid면 대화·문서·판본 상태를 비우고 새로 읽는다. */
  bind(sid: string): void;
  reveal(): void;
  hide(): void;
  /** 작업 폴링이 잡 단계와 진행 정보(시작 시각·구간 진행률)를 알려 준다(진행 카드·취소 버튼·대화 새로고침 판단). */
  onStageChange(stage: Stage, info?: WorkInfo): void;
  refreshChat(): Promise<void>;
  refreshDoc(): Promise<void>;
  refreshWikiStatus(): Promise<void>;
}

/** 새 회의 흐름(녹음·올리기·작업 폴링·하단 도크). features/new가 구현. */
export interface FlowCtl {
  newMeeting(): Promise<void>;
  openDevice(): Promise<void>;
  device(): DeviceMeeting;
  clock(): StampClock | null;
  /** 작업 id를 끝날 때까지 따라가며 도크와 두 작업공간에 단계를 알린다. background면 도크는 건드리지 않는다. */
  pollJob(jobId: string, background?: boolean): Promise<void>;
  /** 외부(목록에서 고른 회의의 "다시 작성")에서 작업을 새 회의 흐름으로 넘겨받을 때. show=false면 화면을 옮기지 않는다. */
  adoptJob(sid: string, jobId: string, show?: boolean): void;
  /** 새로고침 뒤 마지막 녹음 세션 복구(옛 화면의 recoverAfterReload 중 새 회의 부분). */
  recoverLast(skipLast?: boolean): Promise<void>;
}

/** 회의 목록과 고른 회의 상세. features/past가 구현. */
export interface PastCtl {
  refreshSessions(reset?: boolean): Promise<void>;
  refreshFacets(): Promise<void>;
  openDetail(sid: string): Promise<void>;
  openLocal(): Promise<void>;
  showsLocal(): boolean;
  /** 해시(#past, #past?…, #past-<sid>)에서 필터·상세를 복원한다. 처리했으면 true. */
  restoreFromHash(initial?: boolean): Promise<boolean>;
}

export interface DialogsCtl {
  /** 회의명을 그대로 입력해야 지워지는 삭제 확인. 지운 뒤 onDeleted를 부른다. */
  openDelete(sid: string, onDeleted?: () => void): void;
}

export const reg = {} as {
  wsPast: WorkspaceCtl;
  flow: FlowCtl;
  past: PastCtl;
  dialogs: DialogsCtl;
};
