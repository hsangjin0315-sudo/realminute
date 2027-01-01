import { useEffect } from "react";
import { fmtShort } from "./lib/format.ts";
import { STAGE_META } from "./lib/policy.ts";
import { useStore } from "./lib/store.ts";
import { flowStore } from "./features/new/flow-store.ts";

const BASE_TITLE = document.title;

export function StatusTitle() {
  const isRecording = useStore(flowStore, (s) => s.isRecording);
  const elapsedSec = useStore(flowStore, (s) => s.elapsedSec);
  const jobActive = useStore(flowStore, (s) => s.jobActive);
  const stage = useStore(flowStore, (s) => s.stage);
  const silent = useStore(flowStore, (s) => !s.paused && (!!s.micProblem || s.systemAudioFeedback?.kind === "silent"));
  useEffect(() => {
    const head = isRecording ? `${silent ? "⚠ 소리 없음 · " : "● "}녹음 중 ${fmtShort(elapsedSec)}`
      : jobActive && stage === "awaiting_answer" ? "확인 질문"
      : jobActive ? `${STAGE_META[stage]?.text ?? "작업"}…`
      : "";
    document.title = head ? `${head} · ${BASE_TITLE}` : BASE_TITLE;
  }, [isRecording, isRecording ? Math.floor(elapsedSec) : 0, jobActive, stage, silent]);
  return null;
}
