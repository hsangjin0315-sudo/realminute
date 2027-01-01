import type { NativeBridge, NativeLocalRecordingRow } from "../../lib/native-bridge.ts";
import { createStore } from "../../lib/store.ts";
import type { Tone } from "../../ui/status.tsx";

export type LocalRecordingRow = NativeLocalRecordingRow;

const KEY = /^[0-9a-f]{32}$/;
const STATUSES = new Set(["ready", "uploading", "retrying", "blocked", "sent", "discarded"]);

export function isLocalRecordingKey(value: unknown): value is string {
  return typeof value === "string" && KEY.test(value);
}

export function normalizeLocalRows(raw: unknown): LocalRecordingRow[] {
  if (!Array.isArray(raw)) return [];
  const rows: LocalRecordingRow[] = [];
  for (const item of raw) {
    if (!item || typeof item !== "object") continue;
    const row = item as Record<string, unknown>;
    const key = isLocalRecordingKey(row.key) ? row.key : "";
    const status = typeof row.status === "string" && STATUSES.has(row.status)
      ? row.status as LocalRecordingRow["status"] : "";
    if (!key || !status) continue;
    rows.push({
      key,
      date: typeof row.date === "string" ? row.date : "",
      bytes: typeof row.bytes === "number" ? row.bytes : 0,
      status,
      sent: row.sent === true || status === "sent",
      partial: row.partial === true,
      ...(typeof row.sessionId === "string" ? { sessionId: row.sessionId } : {}),
      ...(typeof row.blockedReason === "string" ? { blockedReason: row.blockedReason } : {}),
    });
  }
  return rows;
}

export const localRecordingsStore = createStore<{ rows: LocalRecordingRow[]; generation: number }>({ rows: [], generation: 0 });

export function bumpLocalRecordingsEpoch(): void {
  const { generation } = localRecordingsStore.get();
  localRecordingsStore.set({ rows: [], generation: generation + 1 });
}

export async function loadLocalRecordings(bridge: NativeBridge | null): Promise<void> {
  const { generation } = localRecordingsStore.get();
  if (!bridge || !bridge.knows("recordingUploadQueue")) {
    bumpLocalRecordingsEpoch();
    return;
  }
  const rows = await bridge.listRecordings();
  if (generation === localRecordingsStore.get().generation) {
    localRecordingsStore.set({ rows: normalizeLocalRows(rows), generation });
  }
}

export function localRecordingText(row: LocalRecordingRow): { label: string; detail: string; tone: Tone } {
  switch (row.status) {
    case "ready":
      return { label: "보낼 준비", detail: "이 기기에 있습니다. 서버로 보낼 준비가 됐습니다.", tone: "neutral" };
    case "uploading":
      return { label: "보내는 중", detail: "서버에 올리는 중입니다. 녹음은 이 기기에 남아 있습니다.", tone: "progress" };
    case "retrying":
      return { label: "다시 시도", detail: "서버에 닿지 않아 이 기기에 남아 있습니다. 다시 시도할 수 있습니다.", tone: "warn" };
    case "blocked":
      return {
        label: "보내지 못함",
        detail: row.blockedReason === "device-account"
          ? "녹음한 계정과 지금 로그인한 계정이 달라 보내지 않았습니다. 원래 계정으로 로그인하세요."
          : "서버로 올리지 못했습니다. 녹음은 이 기기에 남아 있습니다.",
        tone: "warn",
      };
    case "sent":
      return { label: "보냄", detail: "서버에 음성을 저장했습니다. 회의록을 열 수 있습니다.", tone: "brand" };
    case "discarded":
      return { label: "취소함", detail: "취소한 녹음입니다.", tone: "neutral" };
  }
}

export function localRecordingActions(row: LocalRecordingRow): { retry: boolean; openSid: string | null; remove: boolean } {
  return {
    retry: row.status === "ready" || row.status === "retrying" || row.status === "blocked",
    openSid: row.sent && row.sessionId ? row.sessionId : null,
    remove: row.status !== "discarded",
  };
}
