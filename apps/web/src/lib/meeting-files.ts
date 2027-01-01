import { ApiError, errMsg, postBinary, q, untilSent } from "./api.ts";
import { cachedIntake, intakeSender, recordingStatus, sendViaIntake } from "./intake.ts";

export type FileKind = "photo" | "attachment";
/** sid: 서버 회의. item: 아직 서버 회의 번호를 모르는 클라우드 녹음의 접수 id. */
export type FileTarget = { sid: string } | { item: string };

export interface FilesResult {
  /** 서버가 돌려준 새 목록. 클라우드로 보냈으면 null(목록은 다시 읽거나 실시간 알림으로 받는다). */
  list: string[] | null;
  landed: number;
  failed: string[];
  /** 클라우드가 받았지만 기다리는 동안 서버가 아직 회의에 넣지 않은 파일 이름 */
  held: string[];
}

export interface FilesOptions {
  onWait?: (err: unknown) => void;
  onProgress?: (done: number, total: number) => void;
  /** 클라우드가 다 받고 서버가 회의에 넣기를 기다리기 시작할 때 */
  onLanding?: () => void;
}

const PATH: Record<FileKind, string> = { photo: "/api/meetings/photo", attachment: "/api/meetings/attachment" };
const NOUN: Record<FileKind, string> = { photo: "사진", attachment: "관련 자료" };
const PULL_INTERVAL_MS = 15000;
export const LANDING_WAIT_MS = PULL_INTERVAL_MS * 3;
const LANDING_POLL_MS = 2000;

const nameOf = (kind: FileKind, file: File) => file.name || (kind === "photo" ? "photo.jpg" : "attachment");

export const cloudFilesOn = () => cachedIntake() !== null;

async function direct(kind: FileKind, sid: string, files: File[], opts: FilesOptions): Promise<FilesResult> {
  const out: FilesResult = { list: null, landed: 0, failed: [], held: [] };
  for (const [i, file] of files.entries()) {
    opts.onProgress?.(i + 1, files.length);
    const send = () => postBinary(`${PATH[kind]}?${q({ session_id: sid, filename: nameOf(kind, file) })}`, file, `${NOUN[kind]} 올리기 실패`);
    try {
      const d = await (opts.onWait ? untilSent(send, opts.onWait) : send());
      const list = kind === "photo" ? d.photos : d.attachments;
      if (Array.isArray(list)) out.list = list;
      out.landed += 1;
    } catch (err) {
      out.failed.push(`${nameOf(kind, file)}: ${errMsg(err)}`);
    }
  }
  return out;
}

async function viaCloud(kind: FileKind, target: FileTarget, files: File[], opts: FilesOptions): Promise<FilesResult> {
  const out: FilesResult = { list: null, landed: 0, failed: [], held: [] };
  const cfg = cachedIntake(0);
  if (!cfg) throw new Error("클라우드로 보낼 권한을 확인하지 못했습니다. 서버에 연결됐을 때 다시 로그인하세요.");
  const send = <T>(fn: () => Promise<T>) => (opts.onWait ? untilSent(fn, opts.onWait) : fn());
  const sent = new Map<string, string>();
  for (const [i, file] of files.entries()) {
    opts.onProgress?.(i + 1, files.length);
    const id = crypto.randomUUID();
    const name = nameOf(kind, file);
    try {
      await sendViaIntake(cfg, id, file, {
        kind, filename: name, mime_type: file.type || "application/octet-stream",
        ...("sid" in target ? { session_id: target.sid } : { item: target.item }),
      }, send);
      sent.set(id, name);
    } catch (err) {
      out.failed.push(`${name}: ${errMsg(err)}`);
    }
  }
  if (sent.size) opts.onLanding?.();
  const status = intakeSender(async (fn) => fn());
  const until = Date.now() + LANDING_WAIT_MS;
  while (sent.size && Date.now() < until) {
    await new Promise((r) => setTimeout(r, LANDING_POLL_MS));
    for (const [id, name] of [...sent]) {
      try {
        if ((await recordingStatus(status, id)).done) { out.landed += 1; sent.delete(id); }
      } catch (err) {
        if (!(err instanceof ApiError && err.data?.block === "intake-failed")) continue;
        out.failed.push(`${name}: ${errMsg(err)}`);
        sent.delete(id);
      }
    }
  }
  out.held = [...sent.values()];
  return out;
}

/** 파일을 차례로 회의에 붙인다. 하나가 실패해도 나머지는 보낸다. */
export function putMeetingFiles(kind: FileKind, target: FileTarget, files: File[], opts: FilesOptions = {}): Promise<FilesResult> {
  if (cloudFilesOn() || !("sid" in target)) return viaCloud(kind, target, files, opts);
  return direct(kind, target.sid, files, opts);
}

export function heldNotice(kind: FileKind, held: string[]): string {
  return held.length ? `${NOUN[kind]} ${held.length}건은 클라우드가 받아 두었습니다. 서버가 받으면 자료 묶음에 들어갑니다.` : "";
}

export function uploadFailureText(noun: string, failed: string[], landed: number, held: string): string {
  const rest = landed > 0 ? " 나머지는 자료 묶음에 들어갔습니다." : "";
  return `${noun} ${failed.length}건 실패(${failed[0]}).${rest}${held ? ` ${held}` : ""} 다시 선택해 올려주세요.`;
}
