import { useEffect, useRef, useState } from "react";
import { ApiError, errMsg } from "../../lib/api.ts";
import { fmtElapsed } from "../../lib/format.ts";
import type { DeviceRecovery } from "../../lib/live-core.ts";
import { liveStore } from "../../lib/live.ts";
import { useStore } from "../../lib/store.ts";
import type { Session } from "../../types.ts";
import { Button, buttonClass } from "../../ui/button.tsx";
import { Sheet } from "../../ui/sheet.tsx";
import { useNoteAdmission } from "../new/RecordingFinishControls.tsx";
import { deviceNotices, meetingLabel, noticeView } from "../new/device-notices.ts";
import { NOTICE_CONTROL } from "./NoticeCard.tsx";
import { refreshRecoveryDetail } from "./past-store.ts";
import {
  analyzeRecovery, applyRecovery, localRecoveryFile, recoveryAudio,
  type RecoveryAnalysis, type RecoveryFile, type RecoveryTarget,
} from "./recording-recovery.ts";

const control = "min-h-11";
const downloadClass = buttonClass({ variant: "link" });
const numberFormat = new Intl.NumberFormat("ko-KR");

const analysisFailure: Record<Exclude<RecoveryAnalysis["status"], "verified">, string> = {
  mismatch: "이 녹음과 파일의 앞부분이 다릅니다. 녹음한 기기에서 해당 회의의 원본을 찾아 선택해 주세요.",
  invalid: "파일의 음성을 읽을 수 없습니다. 녹음한 기기에서 원본을 다시 저장해 주세요.",
  inconclusive: "서버에 보관된 음성과 파일이 같은 녹음인지 확인하지 못했습니다. 기기의 원본을 보관해 주세요.",
  "no-extension": "이 파일에는 서버에 보관된 음성보다 뒤에 녹음된 내용이 없습니다. 다른 기기 사본이 있는지 확인해 주세요.",
};

interface Track {
  id: string;
  role: string;
  name: string;
  waiting: boolean;
  saved?: DeviceRecovery | null;
}

function tracksOf(meeting: Session): Track[] {
  const main = {
    id: meeting.session_id,
    role: "본 녹음",
    name: meeting.owner_name ?? "",
    waiting: meeting.recording_upload_complete === false || meeting.recording_finish_main_unverified === true,
    saved: meeting.device_recovery,
  };
  return [main, ...(meeting.backup_sources ?? []).map((backup, index) => ({
    id: backup.session_id,
    role: `예비 녹음 ${index + 1}`,
    name: backup.owner_name ?? "",
    waiting: backup.status === "completed" && (backup.upload_complete === false || backup.recording_finish_unverified === true),
    saved: backup.device_recovery,
  }))];
}

function saveDeviceFile(file: File) {
  const url = URL.createObjectURL(file);
  const link = document.createElement("a");
  link.href = url;
  link.download = file.name;
  link.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function RecoveryPlayback({ src, label }: { src: string; label: string }) {
  const [error, setError] = useState(false);
  const audio = useRef<HTMLAudioElement>(null);
  return (
    <div className="grid gap-1">
      <audio ref={audio} className="w-full" aria-label={label} controls preload="none" src={src}
        onError={() => setError(true)} onLoadedData={() => setError(false)} />
      {error ? <div role="status">
        <p>음성을 재생하지 못했습니다. 연결을 확인하고 다시 들어 보세요.</p>
        <Button className={control} size="sm" onClick={() => {
          audio.current?.load();
          void audio.current?.play().catch(() => setError(true));
        }}>다시 듣기</Button>
      </div> : null}
    </div>
  );
}

function RecoveryDialog({ meeting, track, ownTrack, canApply, recoverable, close, returnFocus }: {
  meeting: Session;
  track: Track;
  ownTrack: boolean;
  canApply: boolean;
  recoverable: boolean;
  close: () => void;
  returnFocus: React.RefObject<HTMLButtonElement | null>;
}) {
  const [source, setSource] = useState<RecoveryFile | null>(null);
  const [report, setReport] = useState<RecoveryAnalysis | null>(null);
  const [applied, setApplied] = useState<DeviceRecovery | null>(null);
  const [confirmed, setConfirmed] = useState(false);
  const [busy, setBusy] = useState<"device" | "analyze" | "apply" | null>(null);
  const [error, setError] = useState("");
  const request = useRef<AbortController | null>(null);
  const fileInput = useRef<HTMLInputElement>(null);
  const sid = meeting.session_id;
  const target: RecoveryTarget = { session_id: sid, track_id: track.id };
  const finishAt = meeting.recording_finish_requested?.at ?? "";
  const link = useStore(liveStore, (state) => state.link);
  const saved = track.saved ?? applied;
  const candidateId = report?.status === "verified" ? report.candidate_id : undefined;
  const verified = report?.can_apply === true && (report.finish_boundary === "server-received" || report.finish_boundary === "device-bound");
  const eligible = recoverable && canApply && !saved && !!candidateId && verified;
  const admission = useNoteAdmission(sid, meeting.note_revision ?? "", eligible && link === "up");

  useEffect(() => () => request.current?.abort(), []);

  function choose(next: RecoveryFile | null) {
    setSource(next);
    setReport(null);
    setConfirmed(false);
    setError("");
  }

  async function run(operation: NonNullable<typeof busy>, action: (signal: AbortSignal) => Promise<void>) {
    if (request.current) return;
    const controller = new AbortController();
    request.current = controller;
    setBusy(operation);
    setError("");
    try {
      await action(controller.signal);
    } catch (err) {
      if (!controller.signal.aborted) {
        setError(err instanceof ApiError && err.status === 403
          ? "이 녹음의 복구 권한이나 편집 연결을 확인해 주세요."
          : errMsg(err));
      }
    } finally {
      if (request.current === controller && !controller.signal.aborted) {
        request.current = null;
        setBusy(null);
      }
    }
  }

  function stopWaiting() {
    request.current?.abort();
    request.current = null;
    setError(busy === "apply"
      ? "적용 결과를 받지 못했습니다. 같은 파일로 적용 결과를 다시 확인할 수 있습니다."
      : "파일 확인을 중단했습니다. 다시 확인할 수 있습니다.");
    setBusy(null);
  }

  function readDevice() {
    void run("device", async (signal) => {
      const local = await localRecoveryFile(target, finishAt);
      if (signal.aborted) return;
      if (local) choose(local);
      else setError("이 기기에서 대상 녹음의 전체 사본을 찾지 못했습니다. 녹음한 기기에서 저장한 파일을 선택해 주세요.");
    });
  }

  function analyze() {
    if (!source || !recoverable || saved) return;
    setReport(null);
    setConfirmed(false);
    void run("analyze", async (signal) => {
      const result = await analyzeRecovery(target, source, finishAt, signal);
      if (signal.aborted) return;
      if (result.meeting_id === sid && result.track_id === track.id) setReport(result);
      else setError("선택한 회의와 녹음의 확인 결과를 받지 못했습니다. 파일을 다시 확인해 주세요.");
    });
  }

  function apply() {
    if (!eligible || !confirmed || !admission || !report || !candidateId) return;
    void run("apply", async (signal) => {
      const result = await applyRecovery(target, { ...report, candidate_id: candidateId }, admission, signal);
      if (signal.aborted) return;
      setApplied(result);
      void refreshRecoveryDetail(sid);
    });
  }

  const exportId = saved?.candidate_id ?? candidateId;
  return (
    <Sheet open onOpenChange={(open) => { if (!open) close(); }}
      title="기기 녹음 복구" description={meetingLabel({
        title: meeting.title, startedAt: meeting.recording_started_at, meetingDate: meeting.meeting_date, timeZone: meeting.time_zone,
      })} focusTitle returnFocus={returnFocus}
      footer={<>
        <Button className={control} onClick={close}>닫기</Button>
        {eligible ? <Button className={control} variant="primary" disabled={!!busy || !confirmed || !admission}
          onClick={apply}>{busy === "apply" ? "적용하는 중…" : "이 녹음에 적용"}</Button> : null}
      </>}>
      <div className="grid gap-3 text-(length:--rm-size-control)">
        <p className="break-words font-medium">대상 녹음 · {track.role}{track.name ? ` · ${track.name}` : ""}</p>
        {saved ? <>
          <p role="status">이 녹음에 복구한 음성을 보관했습니다.</p>
          <RecoveryPlayback key="saved" label="보관된 복구 음성" src={recoveryAudio(target, "saved")} />
        </> : recoverable ? <>
          <p>자동으로 보내기가 끝나지 않았다면 녹음한 기기에 남은 원본을 확인해 주세요.</p>
          <div className="flex flex-wrap gap-2">
            <input ref={fileInput} hidden aria-label="기기 녹음 파일" type="file" accept=".webm,audio/webm"
              onChange={(event) => {
                const file = event.currentTarget.files?.[0];
                if (file) choose({ file });
                event.currentTarget.value = "";
              }} />
            <Button className={control} size="sm" disabled={!!busy} onClick={() => fileInput.current?.click()}>
              {source ? "다른 파일 선택" : "기기 녹음 파일 선택"}
            </Button>
            {ownTrack ? <Button className={control} size="sm" disabled={!!busy} onClick={readDevice}>
              이 기기 사본 가져오기
            </Button> : null}
          </div>
          {source ? <div className="flex flex-wrap items-center gap-2">
            <span className="min-w-0 break-all">{source.file.name}</span>
            {source.file.type.startsWith("audio/mp4") ? <span>WebM 파일을 선택해 주세요.</span>
              : !report ? <Button className={control} size="sm" disabled={!!busy} onClick={analyze}>파일 확인</Button> : null}
            {source.deviceCopy ? <Button className={control} size="sm" variant="link"
              onClick={() => saveDeviceFile(source.file)}>기기 원본 내보내기</Button> : null}
          </div> : null}
        </> : <p role="status">현재 기기별 보관 상태를 확인해 주세요.</p>}
        {busy ? <div className="flex flex-wrap items-center gap-2">
          <p role="status">{busy === "device" ? "이 기기의 사본을 찾는 중입니다." :
            busy === "analyze" ? "파일과 서버의 음성을 확인하는 중입니다." : "복구 음성을 보관하는 중입니다."}</p>
          <Button className={control} variant="ghost" size="sm" onClick={stopWaiting}>응답 기다리기 중단</Button>
        </div> : null}
        {error && !saved ? <p role="alert" className="text-danger">{error}</p> : null}
        {!saved && report ? report.status !== "verified" ? (
          <p role="status">{analysisFailure[report.status]}</p>
        ) : <>
          <div role="status" className="grid gap-1">
            <p>서버에 보관된 앞부분 {numberFormat.format(report.server_prefix_bytes)}바이트가 일치합니다.</p>
            <p>파일 재생 길이 {fmtElapsed(report.media_duration_seconds)} · 녹음 구간 {report.segments.length}개</p>
            {report.finish_boundary === "server-received" ? <p>파일 전체가 서버의 수신 기록과 일치합니다.</p>
              : report.finish_boundary === "device-bound" ? <p>파일 전체가 종료 전에 녹음된 범위임을 확인했습니다.</p>
              : report.finish_boundary === "receipt-mismatch" ? <p>일치한 앞부분 뒤에 서버 수신 기록과 다른 음성이 있어 적용할 수 없습니다.</p>
              : <p>일치한 앞부분 뒤의 음성이 종료 전에 녹음됐는지 확인할 수 없어 적용할 수 없습니다.</p>}
            {verified && !canApply ? <p>회의 소유자만 복구 음성을 적용할 수 있습니다.</p> : null}
          </div>
          {candidateId ? <RecoveryPlayback key={candidateId} label="복구 후보 미리 듣기"
            src={recoveryAudio(target, "candidate", candidateId)} /> : null}
        </> : null}
        {exportId ? <a className={downloadClass} href={recoveryAudio(target, "export", exportId)} download>올린 원본 내려받기</a> : null}
        {eligible ? <>
          <label className="flex min-h-11 items-center gap-2">
            <input type="checkbox" checked={confirmed} disabled={!!busy} onChange={(event) => setConfirmed(event.currentTarget.checked)} />
            <span>이 회의의 {track.role}에 복구 음성을 적용합니다.</span>
          </label>
          {!admission ? <p role="status">회의 편집 연결을 기다리는 중입니다.</p> : null}
        </> : null}
      </div>
    </Sheet>
  );
}

function useAutomaticSend(sid: string): boolean {
  return useStore(deviceNotices, ({ items }) => Object.values(items).some((notice) =>
    notice.meeting.sid === sid && notice.what === "녹음" &&
    notice.state.kind !== "done" && !noticeView(notice).needsPerson));
}

function readableTracks(meeting: Session, automatic: boolean): { tracks: Track[]; readable: Track[]; available: boolean } {
  if (!meeting.recording_finish_requested || meeting.status !== "completed") return { tracks: [], readable: [], available: false };
  const available = !automatic && !(meeting.backup_sources ?? []).some((backup) => backup.status === "recording");
  const tracks = tracksOf(meeting);
  const access = meeting.recording_recovery_access;
  const readable = tracks.filter(({ id, waiting, saved }) => access && Object.hasOwn(access.track_ownership, id)
    && (saved || (waiting && available)));
  return { tracks, readable, available };
}

export function useRecoveryOffered(meeting: Session | null): boolean {
  const automatic = useAutomaticSend(meeting?.session_id ?? "");
  return !!meeting && readableTracks(meeting, automatic).readable.length > 0;
}

export function RecordingRecovery({ meeting }: { meeting: Session }) {
  const [trackId, setTrackId] = useState<string | null>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const automatic = useAutomaticSend(meeting.session_id);
  const { tracks, readable, available } = readableTracks(meeting, automatic);
  const access = meeting.recording_recovery_access;
  const track = tracks.find(({ id }) => id === trackId && access && Object.hasOwn(access.track_ownership, id));
  if (!track && !readable.length) return null;
  return (
    <>
      {readable.map((entry) => (
        <Button key={entry.id} variant="secondary" className={NOTICE_CONTROL} size="sm" onClick={(event) => {
          trigger.current = event.currentTarget;
          setTrackId(entry.id);
        }}>{entry.role} {entry.saved ? "복구 결과 보기" : "복구"}</Button>
      ))}
      {track && access ? <RecoveryDialog key={track.id} meeting={meeting} track={track}
        ownTrack={access.track_ownership[track.id]} canApply={access.can_apply} recoverable={available && track.waiting}
        close={() => setTrackId(null)} returnFocus={trigger} /> : null}
    </>
  );
}
