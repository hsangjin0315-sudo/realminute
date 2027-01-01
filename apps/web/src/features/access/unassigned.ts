import { ApiError, getJSON, postBinary, postJSON, q } from "../../lib/api.ts";
import { config } from "../../lib/config.ts";
import { session } from "../../lib/csrf.ts";
import { sha256Hex } from "../../lib/intake.ts";
import { outbox, temporaryId, type OutChunk, type OutJob } from "../../lib/outbox.ts";
import { carryRecordingNote } from "../note/carry.ts";
import { dropRecordingNote } from "../note/local-note.ts";
import type { Person } from "./projects-api.ts";

export interface DeviceIntake { key: string; recordedAt: string; started: boolean }

export interface UnassignedRecording { session_id: string; recorded_at: string; state: "receiving" | "received" | "damaged" | "guest" }

type Receipts = Record<string, { len: number; sha: string }>;
interface IntakeReply { session_id: string; receipts: Receipts; complete: boolean; attachments: string[] }

const INPUT_FIELDS = [
  "title", "project", "project_source", "venue", "agenda", "meeting_purpose", "participants_text", "participants_status",
  "speech_language", "audience", "meeting_date",
] as const;

const refusal = (error: string) => new ApiError(error, 409, { ok: false, error });

const isMine = (typed: string) =>
  [config.userEmail, session().userId].some((name) => name && name.toLowerCase() === typed.toLowerCase());

function waitsForIntake(j: OutJob): boolean {
  const typed = temporaryId(j);
  return typed !== null && !!j.deviceStart && j.step !== "discard" && (!!j.claimDeclined || !!j.unfinishedIntakeSid || !isMine(typed));
}

export async function deviceIntakes(): Promise<DeviceIntake[]> {
  if (!await outbox.ok()) throw refusal("이 기기에 보관된 녹음을 읽지 못했습니다. 화면을 새로 고친 뒤 다시 확인하세요.");
  return (await outbox.others()).filter(waitsForIntake).map((j) => ({
    key: j.key, recordedAt: String(j.deviceStart?.recording_started_at ?? ""), started: !!j.unfinishedIntakeSid,
  }));
}

async function wholeRecording(j: OutJob): Promise<OutChunk[]> {
  const stored = await outbox.chunkInventory(j.key);
  if (!stored) throw refusal("이 기기에 보관된 녹음을 읽지 못했습니다. 다시 시도하세요. 음성은 이 기기에 있습니다.");
  const parts = stored.toSorted((a, b) => a.seq - b.seq);
  if (!parts.length || parts.length < j.produced || parts.some((part, seq) => part.seq !== seq))
    throw refusal("이 기기에 보관된 음성 일부가 없어 접수하지 않았습니다. 남은 음성은 이 기기에 있습니다.");
  return parts;
}

const memoOf = (body: Record<string, unknown> | undefined): unknown[] => Array.isArray(body?.memo_blocks) ? body.memo_blocks : [];

function inputsOf(j: OutJob): Record<string, unknown> {
  const start = j.deviceStart ?? {};
  const note = carryRecordingNote("stop", j.key).body;
  return {
    ...Object.fromEntries(INPUT_FIELDS.filter((field) => field in start).map((field) => [field, start[field]])),
    ...j.stopBody, ...note,
    memo_blocks: [...memoOf(start), ...memoOf(j.stopBody), ...memoOf(note)],
  };
}

function startWithoutTypedAccount({ deviceStart: start = {} }: OutJob): Record<string, unknown> {
  return {
    device_recording_key: start.device_recording_key, mime_type: start.mime_type,
    recording_started_at: start.recording_started_at, time_zone: start.time_zone,
  };
}

async function sendWhole(j: OutJob): Promise<void> {
  const parts = await wholeRecording(j);
  const shas = await Promise.all(parts.map((part) => sha256Hex(part.blob)));
  const arrived = (receipts: Receipts, seq: number) => receipts[seq]?.len === parts[seq].blob.size && receipts[seq].sha === shas[seq];
  const intake = await postJSON<IntakeReply>("/api/meetings/unassigned/start", startWithoutTypedAccount(j));
  const marked = await outbox.updateJob(j.key, (latest) => { latest.unfinishedIntakeSid = intake.session_id; });
  if (marked.kind !== "updated") throw refusal("접수 상태를 이 기기에 저장하지 못했습니다. 저장 공간을 확인한 뒤 다시 시도하세요. 음성은 이 기기에 있습니다.");
  let { receipts } = intake;
  if (!intake.complete) {
    for (const [seq, part] of parts.entries()) {
      if (arrived(receipts, seq)) continue;
      await postBinary(`/api/meetings/unassigned/chunk?${q({ session_id: intake.session_id, seq })}`, part.blob, "음성 보내기 실패");
    }
    const files = await Promise.all(j.attachments.map(async (file) => ({ ...file, sha: await sha256Hex(file.blob) })));
    const there = new Set(intake.attachments);
    for (const file of files) {
      if (there.has(file.sha)) continue;
      await postBinary(`/api/meetings/unassigned/attachment?${q({ session_id: intake.session_id, filename: file.name })}`, file.blob, "첨부 파일 보내기 실패");
      there.add(file.sha);
    }
    ({ receipts } = await postJSON<IntakeReply>("/api/meetings/unassigned/stop", {
      ...inputsOf(j), session_id: intake.session_id, duration_seconds: j.elapsedSec,
      chunk_total: parts.length, chunk_produced: parts.length, attachments: files.map((file) => file.sha),
      ...(j.interrupted || j.step === "recording" ? { interrupted: true } : {}),
    }));
  }
  if (Object.keys(receipts).length !== parts.length || !parts.every((_, seq) => arrived(receipts, seq)))
    throw refusal("서버가 받은 음성이 이 기기의 음성과 같은지 확인하지 못했습니다. 다시 접수하세요. 음성은 이 기기에 있습니다.");
  if (!await outbox.clearRecording(j.key))
    throw refusal("접수는 마쳤지만 이 기기에 보관된 녹음을 지우지 못했습니다. 다시 접수를 누르면 확인한 뒤 지웁니다.");
  dropRecordingNote(j.key);
}

export async function receiveTemporary(key: string): Promise<void> {
  if (!navigator.locks) throw refusal("이 브라우저에서는 접수할 수 없습니다. 브라우저를 업데이트한 뒤 다시 시도하세요.");
  await navigator.locks.request(`enp-outbox:${key}`, { ifAvailable: true }, async (lock) => {
    if (!lock) throw refusal("다른 창에서 이 녹음을 쓰고 있습니다. 그 창에서 마친 뒤 다시 시도하세요.");
    const latest = await outbox.readJob(key);
    if (latest.kind !== "updated" || !waitsForIntake(latest.job)) throw refusal("접수할 녹음이 이 기기에 없습니다. 목록을 새로 고치세요.");
    await sendWhole(latest.job);
  });
}

export const loadUnassigned = () =>
  getJSON<{ recordings: UnassignedRecording[]; accounts: Person[] }>("/api/meetings/unassigned");

export const assignOwner = (sessionId: string, account: string) =>
  postJSON("/api/meetings/unassigned/assign", { session_id: sessionId, account });
