import { postBinary, postJSON, q } from "../../lib/api.ts";
import { sha256Hex } from "../../lib/intake.ts";
import type { DeviceRecovery } from "../../lib/live-core.ts";
import { outbox } from "../../lib/outbox.ts";

export interface RecoveryTarget {
  session_id: string;
  track_id: string;
}

export type RecoveryFile = { file: File; deviceCopy?: never }
  | { file: File; deviceCopy: true; capturedBefore?: string };

interface RecoveryConfirmation {
  candidate_id: string;
  state_version: string;
  candidate_sha256: string;
  server_prefix_sha256: string;
  export_sha256: string;
}

export interface RecoveryAnalysis extends Omit<RecoveryConfirmation, "candidate_id"> {
  meeting_id: string;
  track_id: string;
  status: "verified" | "mismatch" | "inconclusive" | "invalid" | "no-extension";
  server_prefix_bytes: number;
  media_duration_seconds: number;
  segments: { media_start_seconds: number; media_duration_seconds: number }[];
  finish_boundary?: "server-received" | "device-bound" | "unconfirmed" | "receipt-mismatch";
  can_apply: boolean;
  candidate_id?: string;
}

const endpoint = "/api/meetings/recovery";

export async function analyzeRecovery(
  target: RecoveryTarget, source: RecoveryFile, finishAt: string, signal: AbortSignal,
): Promise<RecoveryAnalysis> {
  const evidence = source.deviceCopy && source.capturedBefore ? {
    finish_at: finishAt,
    captured_before: source.capturedBefore,
    export_sha256: await sha256Hex(source.file),
  } : {};
  signal.throwIfAborted();
  return postBinary(`${endpoint}/analyze?${q({ ...target, ...evidence })}`, source.file, "파일을 확인하지 못했습니다", signal);
}

export function applyRecovery(
  target: RecoveryTarget, candidate: RecoveryConfirmation, admission: string, signal: AbortSignal,
): Promise<DeviceRecovery> {
  const { candidate_id, state_version, candidate_sha256, server_prefix_sha256, export_sha256 } = candidate;
  return postJSON(`${endpoint}/apply`, {
    ...target, candidate_id, state_version, candidate_sha256, server_prefix_sha256, export_sha256,
    confirm: true, admission,
  }, { signal });
}

export function recoveryAudio(
  target: RecoveryTarget, kind: "candidate" | "export" | "saved", candidateId?: string,
): string {
  return `${endpoint}/audio?${q({ ...target, kind, candidate_id: candidateId })}`;
}

export async function localRecoveryFile(target: RecoveryTarget, finishAt: string): Promise<RecoveryFile | null> {
  const jobs = (await outbox.jobs()).filter((job) =>
    job.origin === "recording" && job.sid === target.track_id
    && (job.backupOf ?? job.sid) === target.session_id
    && job.step !== "recording" && job.step !== "discard");
  const [job] = jobs;
  if (jobs.length !== 1 || !job.produced) return null;
  const parts = (await outbox.chunks(job.key)).sort((a, b) => a.seq - b.seq);
  if (parts.length !== job.produced || parts.some((part, i) => part.seq !== i || !part.blob.size)) return null;

  const cutoff = Date.parse(finishAt);
  let latest = "";
  let bounded = job.remoteFinishAt === finishAt && Number.isFinite(cutoff);
  for (const part of parts) {
    const upper = part.capturedBefore;
    const time = Date.parse(upper ?? "");
    if (!upper || !/(?:Z|[+-]\d{2}:\d{2})$/.test(upper) || !Number.isFinite(time) || time > cutoff) bounded = false;
    else if (!latest || time > Date.parse(latest)) latest = upper;
  }
  const type = parts[0].blob.type || "audio/webm";
  const extension = type.startsWith("audio/mp4") ? "m4a" : "webm";
  return {
    file: new File(parts.map((part) => part.blob), `${target.track_id}.${extension}`, { type }),
    deviceCopy: true,
    capturedBefore: bounded && extension === "webm" ? latest : undefined,
  };
}
