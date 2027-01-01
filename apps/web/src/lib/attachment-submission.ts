import { ApiError, postJSON } from "./api.ts";
import { createStore } from "./store.ts";
import { askConfirm } from "./confirm.ts";
import {
  askReferenceConsent,
  parseReferenceConsentConflict,
  ReferenceConsentCancelled,
} from "./reference-consent.ts";
import { applyLocalReferenceConsent } from "../features/note/options.ts";
import { outsideLabel } from "../features/note/press.ts";
import { announceNote } from "../features/past/note-announce.ts";

interface MissingAttachment { id: string; name: string }
interface Choice { files: MissingAttachment[]; sendsTo?: string[]; choose: (proceed: boolean) => void }
export const missingAttachmentChoice = createStore<{ pending: Choice | null }>({ pending: null });
export class AttachmentSubmissionCancelled extends Error {
  constructor() { super("참고 파일 제외를 취소했습니다. 입력은 보존되어 있습니다."); }
}

export class ShortRecordingCancelled extends Error {
  constructor() { super("진행하지 않았습니다. 짧은 녹음과 입력은 보관했습니다."); }
}

interface ShortChoice { sessionId: string | null; choose: (proceed: boolean) => void }
export const shortRecordingChoice = createStore<{ pending: ShortChoice | null }>({ pending: null });
let shortConfirmUiAvailable = false;
export function setShortConfirmUiAvailable(value: boolean): void {
  shortConfirmUiAvailable = value;
}
export function isShortConfirmUiAvailable(): boolean {
  return shortConfirmUiAvailable;
}
export async function confirmShortRecording(current: () => boolean = () => true, sessionId: string | null = null): Promise<boolean> {
  if (!current()) return false;
  shortRecordingChoice.get().pending?.choose(false);
  const proceed = await new Promise<boolean>((resolve) => {
    const choice: ShortChoice = { sessionId, choose(value) {
      if (shortRecordingChoice.get().pending !== choice) return;
      shortRecordingChoice.set({ pending: null });
      resolve(value);
    } };
    shortRecordingChoice.set({ pending: choice });
    announceNote("녹음이 매우 짧아 내용이 부족할 수 있습니다. 그래도 회의록을 만들까요?");
  });
  return proceed && current();
}

/** A fresh omission always needs its own confirmation; transport retries reuse only exact consent. */
export async function postTranscribe<T = Record<string, any>>(
  payload: Record<string, unknown>, current: () => boolean = () => true,
  send: (request: Record<string, unknown>) => Promise<T> = request => postJSON<T>("/api/meetings/transcribe", request),
): Promise<T> {
  const request = { ...payload };
  const sendsTo = (request.author_choice as { sends_to?: string[] } | undefined)?.sends_to;
  for (;;) {
    try { return await send(request); }
    catch (err) {
      if (err instanceof ApiError && err.status === 422 && err.data.block === "recording-too-short" && !request.force_short) {
        if (!current()) throw new ShortRecordingCancelled();
        if (isShortConfirmUiAvailable()) {
          if (!(await confirmShortRecording(current, typeof request.session_id === "string" ? request.session_id : null))) throw new ShortRecordingCancelled();
          request.force_short = true;
          continue;
        }
        if (!(await askConfirm({ title: "짧은 녹음으로 회의록을 만들까요?", description: "녹음이 매우 짧아 내용이 부족할 수 있습니다. 그래도 회의록을 만들까요?", confirmLabel: outsideLabel("회의록 만들기", sendsTo) }))) throw new ShortRecordingCancelled();
        if (!current()) throw new ShortRecordingCancelled();
        request.force_short = true;
        continue;
      }
      const consentConflict = parseReferenceConsentConflict(err);
      if (consentConflict) {
        const answer = await askReferenceConsent(consentConflict, current);
        if (answer.kind === "cancel" || !current()) throw new ReferenceConsentCancelled();
        if (answer.decision === "always") {
          applyLocalReferenceConsent(answer.places, "always");
        }
        request.reference_consent = { decision: answer.decision, places: answer.places };
        continue;
      }
      if (!(err instanceof ApiError) || err.status !== 409 || err.data.block !== "missing-attachments") throw err;
      const files = (err.data.missing_attachments as MissingAttachment[] | undefined)
        ?.filter((f) => typeof f.id === "string" && typeof f.name === "string");
      if (!files?.length || !current()) throw new AttachmentSubmissionCancelled();
      // Two concurrent requests must not share or overwrite a person's consent.
      missingAttachmentChoice.get().pending?.choose(false);
      const proceed = await new Promise<boolean>((resolve) => {
        const choice: Choice = { files, sendsTo, choose(value) {
          if (missingAttachmentChoice.get().pending !== choice) return;
          missingAttachmentChoice.set({ pending: null });
          resolve(value);
        } };
        missingAttachmentChoice.set({ pending: choice });
      });
      if (!proceed || !current()) throw new AttachmentSubmissionCancelled();
      request.acknowledged_missing_attachment_ids = [
        ...((request.acknowledged_missing_attachment_ids as string[] | undefined) ?? []),
        ...files.map((f) => f.id),
      ];
    }
  }
}
