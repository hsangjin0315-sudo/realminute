// 서버 응답 모양 중 화면이 읽는 필드만 적는다. 서버가 정본이며 나머지 필드는 그대로 통과한다.
import type { BackupSource, DeviceRecovery, RecordingFinishRequest } from "./lib/live-core.ts";

export type Stage =
  | "queued" | "running" | "transcribed" | "authoring" | "awaiting_answer" | "transcript_low"
  | "review_pending" | "transcript_completed" | "validation_failed" | "failed" | "unclear_retry_needed"
  | "author_skipped" | "simulated" | "cancelled" | "idle" | (string & {});

export type Bucket = "active" | "awaiting" | "done" | "failed" | "deleted" | (string & {});

export interface Participant { org?: string; names?: string[]; raw?: string }

export type RebuildOperation = "transcript_only" | "author_only";

export interface RebuildRecommendations {
  speech_language_changed: boolean | null;
  transcript_changed: boolean | null;
  meeting_info_changed: boolean | null;
  can_retranscribe?: boolean;
  can_rewrite?: boolean;
}

export interface TrimSuggestion {
  duration_sec: number;
  suggested_end_sec: number | null;
  message: string;
}

export interface TrimResult {
  end_formatted: string;
  original_duration_formatted: string;
}

export interface Session {
  session_id: string;
  can_edit?: boolean;
  trim_info?: { end_formatted?: string };
  transcript_check?: { usable?: boolean; low?: boolean };
  rebuild_recommendations?: RebuildRecommendations;
  /** Changes on restore; memo writers must keep the revision of the copy they opened. */
  note_revision?: string;
  title?: string;
  participants_status?: string;
  project?: string;
  project_id?: string;
  project_source?: string;
  venue?: string;
  agenda?: string;
  meeting_purpose?: string;
  author_model?: string;
  /** 녹음 속 대화 언어: 예: "ko-uz-ru". */
  speech_language?: string;
  status?: string;
  /** metadata.json을 읽지 못해 "정보 손상"으로만 남은 세션(서버가 파일을 바꾸지 않음). */
  metadata_damaged?: boolean;
  transcribe_status?: string;
  created_at?: string;
  meeting_date?: string;
  /** 녹음 시작 시각(시간대 오프셋 포함). 파일 올리기에는 없다. */
  recording_started_at?: string | null;
  last_chunk_at?: string | null;
  /** 함께 녹음한 기기의 예비 녹음(#314). */
  backup_sources?: BackupSource[];
  merge_info?: { sources?: Array<{ label: string; duration_sec: number }> } | null;
  recording_finish_requested?: RecordingFinishRequest | null;
  recording_finish_pending?: boolean;
  recording_upload_complete?: boolean;
  recording_finish_unverified?: boolean;
  recording_finish_acknowledged?: boolean;
  recording_finish_main_unverified?: boolean;
  device_recovery?: DeviceRecovery | null;
  recording_recovery_access?: { can_apply: boolean; track_ownership: Record<string, boolean> };
  /** AI가 바꾼 회의 정보 기록(되돌리기·다시 적용). */
  info_changes?: InfoChange[];
  audience?: string;
  review_stage?: Stage;
  minutes_current_version?: number | null;
  pending_questions?: Question[];
  pending_questions_version?: number | null;
  duration_seconds?: number;
  recording_source?: string;
  time_zone?: string;
  status_bucket?: Bucket;
  deleted_at?: string;
  /** 녹음하거나 파일을 올린 사람의 계정(이메일)과 표시 이름. 호스트가 알려 줄 때만 있다. */
  owner?: string | null;
  owner_name?: string | null;
  /** 끊긴 녹음을 다른 사람이 끝냈을 때 그 사람. */
  stopped_by?: { id?: string; name?: string; at?: string } | null;
  /** stopped_by가 녹음한 사람 본인이면 true, 다른 사람이면 false, 사람 기록이 없으면 null(서버 판정). */
  stopped_by_owner?: boolean | null;
  /** 녹음 기기 없이 받은 음성으로 마무리를 확정한 사람. */
  finalized_by?: { id?: string; name?: string; at?: string } | null;
  /** 서버가 판정: 지금 「받은 음성으로 마무리」를 할 수 있다(끊겨 끝난 뒤 기기 마침이 없고, 새 음성이 한동안 없음). */
  finalize_received_open?: boolean;
  /** 지금까지 받은 음성 조각 수. */
  received_chunks?: number;
  /** 세션 상세에만 온다: 받은 조각 번호별 길이와 해시. */
  chunk_index?: Record<string, { len?: number; sha?: string }>;
  /** chunk_index 항목 수가 received_chunks와 다르다. */
  chunk_index_partial?: boolean;
  /** 서버의 녹음 소리 검사. silent = 처음부터 끝까지 소리가 없음, spans = 1분 넘게 소리가 끊긴 구간(초). */
  audio_check?: { peak_db?: number | null; silent?: boolean; spans?: Array<[number, number | null]>; received_sec?: number; gap_sec?: number } | null;
  /** 마지막 전사 영수증. mode "memo_only" = 소리 없는 녹음이라 전사 없이 메모만으로 썼다. */
  last_transcript_receipt?: { mode?: string } | null;
  /** 녹음 기기가 남긴 마이크 정보와 녹음 중 마이크 경고 기록(소리 없는 녹음의 원인 단서). */
  mic_info?: { label?: string; device_count?: number; muted?: boolean; picked?: boolean } | null;
  mic_events?: Array<{ sec: number; kind: string; gap_sec?: number }> | null;
  /** 녹음 문제 기록(#217): 빠진 조각·묻지 않은 전사 등. 화면 배지·상세·회의록 끝 「녹음 상태」의 원천. */
  recording_issues?: RecordingIssue[] | null;
  context_status?: { at: string; sources: Record<string, { status: string; error_code?: string }> } | null;
  /** 녹음 중일 때 마지막 음성 조각 뒤로 흐른 초(서버 시계). */
  audio_silence_sec?: number | null;
  /** 서버가 길이·색인이 있는 재생용 사본을 만들어 두었다(없으면 브라우저 녹음 WebM은 길이를 모른다). 서버가 알려 줄 때만 있다. */
  playback_ready?: boolean;
  /** 녹음 중인데 녹음 기기에서 한동안 음성이 오지 않았다. */
  recording_stalled?: boolean;
  paused_end_allowed?: boolean;
  /** 녹음 기기가 일시정지를 알렸다. 이 동안은 조각이 없어도 끊김이 아니다(서버 RECORDING_PAUSE_MAX_SEC = 4시간까지). */
  paused?: boolean;
  /** 일시정지를 시작한 서버 시각(ISO). 일시정지 중이 아니면 null. */
  paused_since?: string | null;
  /** 지금까지 끝난 일시정지 합계(초). 서버 metadata 정본, 목록·상세에 그대로 온다. */
  paused_total_sec?: number | null;
  /** "cloud"면 클라우드 접수를 거쳐 늦게 도착하는 녹음. 서버는 끊김으로 판정하지 않는다. */
  recording_relay?: string;
  /** 클라우드 녹음: 아직 클라우드에 있고 서버에 오지 않은 1초 조각 수. */
  relay_behind_parts?: number | null;
  /** 클라우드 녹음: 휴대폰이 마침·취소를 눌렀다(서버는 아직 다 받지 못했을 수 있다). */
  relay_sealed?: boolean;
  /** 클라우드 접수가 마지막으로 이 녹음을 본 시각(ISO). */
  relay_seen_at?: string | null;
  index?: { meeting_kind?: "project" | "ops" | string; project_key?: string; participants?: Participant[]; basis_date?: string; basis_date_source?: string };
  wiki?: { bucket?: string; existing?: boolean } | null;
  /** 진행 중 작업의 대기 위치(서버 SingleJobRunner.queue_info). 없으면 null. */
  queue?: { job_id?: string; phase?: string; lane?: string; position?: number | null; depth?: number | null; ahead?: number | null; running?: boolean | null; stage?: string } | null;
  awaiting_reference_consent?: boolean;
  [k: string]: unknown;
}

export interface Question {
  id: string;
  question?: string;
  context?: string;
  header?: string;
  suggested_answer?: string;
  options?: string[];
}

/** 녹음 문제 1건(서버 recording_issues와 같은 모양). */
export interface RecordingIssue {
  kind: string;
  label: string;
  detail: string;
  ranges: Array<[string, string]>;
  fallback: string;
  outcome: "fixed" | "partial" | "unresolved" | string;
  at: string;
}

export interface ChatMessage {
  id: string;
  ts?: string;
  role: "agent" | "user" | "system" | string;
  kind: "stage" | "report" | "revision" | "question" | "answer" | "request" | string;
  text?: string;
  job_id?: string | null;
  version?: number | null;
  question_ids?: string[] | null;
  questions?: Question[];
  source?: string | null;
}

export interface Job {
  stage?: Stage;
  session_id?: string;
  error?: string;
  created_at?: string;
  /** 대기 위치(서버가 /api/meetings/job에 붙인다). */
  queue_lane?: string;
  queue_position?: number;
  queue_depth?: number;
  queue_ahead?: number;
  queue_running?: boolean;
  /** 단계 이력(서버 현지 시각). 답변 뒤 재개는 awaiting_answer 다음 항목부터 센다. */
  stages?: { stage?: string; at?: string }[];
  request?: { kind?: string; operation?: string; first_transcript?: boolean; awaiting_reference_consent?: boolean } | null;
  result?: {
    minutes_version?: number;
    minutes_current_version?: number;
    questions?: Question[];
    transcribe_progress?: { done: number; total: number };
    progress_text?: string;
  };
}

export interface VersionFile { name: string; kind: "main" | "external" | string }
export interface VersionRecord {
  version: number;
  /** A purpose code, or "unknown" when classification ran without enough evidence. */
  meeting_purpose?: string;
  meeting_purpose_mode?: "auto" | "manual";
  /** "backfill": labelled after the fact; the text was not written for this purpose. */
  meeting_purpose_source?: string;
  created_at?: string;
  stage?: string;
  /** "user_edit"이면 사람이 화면에서 직접 고쳐 백필한 판본이다. */
  origin?: string;
  base_version?: number;
  profile?: { writer?: string };
  files?: VersionFile[];
  trace?: {
    review?: { of_version?: number; model?: string; report_text?: string; changes?: unknown[] };
    user_edit?: { base_version?: number; info_fields?: string[] };
    actual_author?: { md_path?: string; md?: string };
    actual_review?: { md_path?: string; md?: string };
  };
}
export interface VersionIndex { current_version?: number; versions: VersionRecord[] }

export interface Audience { id: string; label: string; copies?: string }
export interface ProfileOptions { audiences: Audience[]; default_audience?: string; short_confirm_sec?: number }

export interface ProjectOption { id: string; label: string }

export interface Recovery {
  session_id?: string;
  phase?: string;
  action?: "review_resume" | "wiki_resume" | "ops" | string;
  recoverability?: string;
  action_detail?: string;
  /** Additive: short cause, next action and sanitized technical detail of a failed job. */
  fail_code?: string;
  fail_cause?: string;
  fail_hint?: string;
  fail_transcription_rejected?: boolean;
  fail_detail?: string;
  reason_code?: string;
  request_id?: string;
  job_id?: string;
  target_version?: number | null;
  review_job?: {
    job_id: string;
    stage: string;
    base_version: number;
    result_version?: number | null;
    created_at?: string;
    now?: string;
  };
  /** phase=transcript_low일 때 세션의 대화 언어. */
  speech_language?: string;
  transcript_check?: { usable?: boolean };
  wiki_directions?: { reference: { connected: boolean }; publish: { connected: boolean; state: string; reason?: string } } | null;
}

export type MemoSource = "pre" | "recording" | "post" | "none";
export interface MemoBlock {
  id: string;
  text: string;
  clockTs: string | null;
  audioSec: number | null;
  source: MemoSource | null;
  updatedTs: string | null;
}

/** 서버가 알려 주는 AI의 회의 정보 변경. field는 title·meeting_date·meeting_time·venue·participants_text·agenda·project. */
export interface InfoChange {
  id: string;
  field: string;
  before: string;
  after: string;
  by: "ai" | string;
  version: number;
  state: "applied" | "undone";
}
