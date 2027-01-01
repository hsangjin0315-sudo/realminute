import { createStore } from "../../lib/store.ts";

export const trashPolicy = createStore<{ automaticPurge: boolean | null }>({ automaticPurge: null });

export const TRASH_STATUS_LABEL = "휴지통";
export const DELETE_TRASH_RESTORE_HINT = "30일 안에 「휴지통」에서 복원할 수 있습니다.";
export const TRASH_RESTORE_HINT = "휴지통에 있는 동안 복원할 수 있습니다.";
