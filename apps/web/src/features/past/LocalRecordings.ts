import { createElement, useEffect } from "react";
import { askConfirm } from "../../lib/confirm.ts";
import { getNativeBridge } from "../../lib/native-bridge.ts";
import { useStore } from "../../lib/store.ts";
import { bumpLocalRecordingsEpoch, loadLocalRecordings, localRecordingsStore } from "./local-recordings.ts";
import { LocalRecordings } from "./LocalRecordings.tsx";
import { openDetail } from "./past-store.ts";

export function LocalRecordingsPanel() {
  const { rows, generation } = useStore(localRecordingsStore);
  const bridge = getNativeBridge();

  useEffect(() => {
    if (!bridge) return;
    let active = true;
    const refresh = () => {
      if (active && bridge.knows("recordingUploadQueue")) void loadLocalRecordings(bridge);
    };
    const clear = () => {
      active = false;
      bumpLocalRecordingsEpoch();
    };
    const verified = () => {
      bumpLocalRecordingsEpoch();
      active = true;
      refresh();
    };
    const ended = ["minutes-logout", "minutes-session-ended", "minutes-native-session-ended",
      "minutes-native-account-unverified"];
    for (const event of ended) window.addEventListener(event, clear);
    window.addEventListener("minutes-native-account-verified", verified);
    const stopUpload = bridge.onSegmentUploadState(refresh);
    const stopRecording = bridge.onRecordingFinished(refresh);
    refresh();
    return () => {
      stopUpload();
      stopRecording();
      for (const event of ended) window.removeEventListener(event, clear);
      window.removeEventListener("minutes-native-account-verified", verified);
      clear();
    };
  }, [bridge]);

  if (!bridge?.knows("recordingUploadQueue")) return null;

  const current = () => generation === localRecordingsStore.get().generation;
  const reload = () => { if (current()) void loadLocalRecordings(bridge); };

  return createElement(LocalRecordings, {
    rows,
    onRetry: (key: string) => {
      if (current()) void bridge.retryUpload(key).then(reload);
    },
    onDelete: (key: string) => {
      void askConfirm({
        title: "이 기기의 녹음을 지울까요?",
        description: "지운 음성은 이 기기에서 복원할 수 없습니다.",
        confirmLabel: "지우기",
        danger: true,
      }).then(async (ok) => {
        if (!ok || !current()) return;
        await bridge.deleteRecording(key);
        reload();
      });
    },
    onOpenMinutes: (sid: string) => { if (current()) void openDetail(sid); },
  });
}
