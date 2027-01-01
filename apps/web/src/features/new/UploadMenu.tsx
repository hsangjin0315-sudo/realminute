import { useReducer, useRef, useState } from "react";
import { Camera, FileUp, ImagePlus, Music4, Plus } from "lucide-react";
import { errMsg, untilSent } from "../../lib/api.ts";
import { cloudFilesOn, heldNotice, putMeetingFiles, uploadFailureText, type FileKind, type FileTarget } from "../../lib/meeting-files.ts";
import { addTaken, takenCount } from "../workspace/photos.ts";
import { RecorderPopover } from "./RecorderPopover.tsx";
import { cn } from "../../lib/cn.ts";
import { useStore } from "../../lib/store.ts";
import { has } from "../../lib/config.ts";
import { localNoteStore } from "../note/local-note.ts";
import { flowStore } from "./flow-store.ts";
import { dismissToast, toast } from "../../lib/toast.ts";
import { UPLOAD_NOWHERE, uploadNotice } from "../past/notice-host.ts";
import { device, deviceCloudItem, ensureUploadTarget } from "./flow.ts";

const NO_MEETING_REASON = has("photo")
  ? "서버에 연결되면 사진과 관련 자료를 올릴 수 있습니다."
  : "서버에 연결되면 관련 자료를 올릴 수 있습니다.";

const cloudItem = () => (cloudFilesOn() ? deviceCloudItem() : null);

type Phrases = { noun: string; object: string; sent: string; held: string; added: string };

const PHOTO: Phrases = {
  noun: "사진",
  object: "사진을",
  added: "사진을 자료 묶음에 올렸습니다.",
  sent: "사진을 올렸습니다.",
  held: "사진은 이 창에 보관 중입니다. 연결되면 자동으로 보냅니다. 보낼 때까지 이 창을 닫지 마세요.",
};
const MATERIAL: Phrases = {
  noun: "관련 자료",
  object: "관련 자료를",
  added: "관련 자료를 자료 묶음에 올렸습니다.",
  sent: "관련 자료를 올렸습니다.",
  held: "관련 자료는 이 창에 보관 중입니다. 연결되면 자동으로 보냅니다. 보낼 때까지 이 창을 닫지 마세요.",
};

function say(sid: string, text: string, tone: "warn" | "danger") {
  uploadNotice.set({ sid, tone, text });
}

function settle(sid: string) {
  const at = uploadNotice.get().sid;
  if (at === sid || at === UPLOAD_NOWHERE) uploadNotice.set({ sid: null, tone: "warn", text: "" });
}

function noteWait(p: Phrases, sid: () => string) {
  return (err: unknown) => {
    if (err == null) { settle(sid()); toast(p.sent); }
    else say(sid(), p.held, "warn");
  };
}

async function resolveTarget(): Promise<FileTarget> {
  const d = device();
  if (d.at === "meeting") return { sid: d.sid };
  if (d.at === "local") {
    const item = cloudItem();
    if (item) return { item };
    throw new Error(NO_MEETING_REASON);
  }
  const sid = await ensureUploadTarget();
  if (!sid) throw new TypeError("offline");
  return { sid };
}

export function UploadMenu({ recording, onAudioFile, triggerClassName, disabled }: {
  recording: boolean;
  onAudioFile?: () => void;
  triggerClassName: string;
  disabled?: boolean;
}) {
  const cameraRef = useRef<HTMLInputElement>(null);
  const photoRef = useRef<HTMLInputElement>(null);
  const attRef = useRef<HTMLInputElement>(null);
  const opener = useRef<HTMLButtonElement>(null);
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);
  const [, bump] = useReducer((n: number) => n + 1, 0);
  useStore(flowStore);
  useStore(localNoteStore);
  const here = device();
  const noMeeting = here.at === "local" && !cloudItem();
  const count = here.at === "meeting" ? takenCount(here.sid) : 0;

  async function put(kind: FileKind, p: Phrases, files: File[]) {
    if (!files.length || busy) return;
    setBusy("올리는 중");
    let landing = 0;
    const at = device();
    let sid = at.at === "meeting" ? at.sid : UPLOAD_NOWHERE;
    try {
      const wait = noteWait(p, () => sid);
      const target = await untilSent(resolveTarget, wait);
      if ("sid" in target) sid = target.sid;
      const r = await putMeetingFiles(kind, target, files, {
        onWait: wait,
        onProgress: (i, n) => { if (n > 1) setBusy(`올리는 중 ${i}/${n}`); },
        onLanding: () => { landing = toast(`${p.object} 회의에 넣는 중입니다.`); },
      });
      if (kind === "photo" && r.landed && "sid" in target) {
        addTaken(target.sid, r.landed);
        bump();
      }
      dismissToast(landing);
      const held = heldNotice(kind, r.held);
      if (r.failed.length) {
        say(sid, uploadFailureText(p.noun, r.failed, r.landed, held), "danger");
      } else if (held) {
        say(sid, held, "warn");
      } else {
        settle(sid);
        toast(p.added);
      }
    } catch (err) {
      say(sid, errMsg(err), "danger");
    } finally {
      setBusy(null);
    }
  }

  const label = busy ?? (count ? `올리기 (이번 회의 사진 ${count}장)` : "올리기");
  const photoActions = !has("photo") ? [] : [
    { label: "카메라", icon: <Camera />, disabled: noMeeting, select: () => cameraRef.current?.click() },
    { label: "사진", icon: <ImagePlus />, disabled: noMeeting, select: () => photoRef.current?.click() },
  ];
  const actions = [
    ...photoActions,
    { label: "관련 자료", icon: <FileUp />, disabled: noMeeting, select: () => attRef.current?.click() },
  ];
  if (!recording && onAudioFile) actions.push({ label: "녹음 파일", icon: <Music4 />, disabled: false, select: onAudioFile });
  return (
    <>
      <button
        ref={opener}
        type="button"
        aria-label={label}
        aria-expanded={open}
        aria-haspopup="dialog"
        disabled={disabled || busy !== null}
        onClick={() => setOpen(!open)}
        className={cn(triggerClassName, "relative")}
      >
        <Plus aria-hidden className="size-5" />
        {count > 0 ? <span aria-hidden className="absolute -top-1 -right-1 min-w-4 rounded-full bg-inverse px-0.5 type-small text-inverse-fg">{count}</span> : null}
      </button>
      <RecorderPopover open={open} opener={opener.current} onOpenChange={setOpen} label="첨부할 자료 고르기" focusFirst>
        {actions.map(({ icon, label: action, select, disabled: unavailable }) => (
          <button
            key={action}
            type="button"
            disabled={unavailable}
            onClick={() => {
              setOpen(false);
              opener.current?.focus({ preventScroll: true });
              select();
            }}
            className="flex min-h-11 w-full items-center gap-2.5 rounded-xl px-2 py-2 text-left type-body hover:bg-hover focus-visible:ring-2 focus-visible:ring-brand disabled:opacity-60 [&_svg]:size-4"
          >
            {icon}{action}
          </button>
        ))}
        {noMeeting ? <p className="px-2 py-1 type-label text-fg-muted">{NO_MEETING_REASON}</p> : null}
      </RecorderPopover>
      <input
        ref={cameraRef}
        type="file"
        accept="image/*"
        capture="environment"
        className="hidden"
        aria-label="카메라 파일 선택"
        onChange={(e) => {
          const files = Array.from(e.target.files ?? []);
          e.target.value = "";
          void put("photo", PHOTO, files);
        }}
      />
      <input
        ref={photoRef}
        type="file"
        accept="image/*"
        multiple
        className="hidden"
        aria-label="사진 선택"
        onChange={(e) => {
          const files = Array.from(e.target.files ?? []);
          e.target.value = "";
          void put("photo", PHOTO, files);
        }}
      />
      <input
        ref={attRef}
        type="file"
        multiple
        className="hidden"
        aria-label="관련 자료 선택"
        onChange={(e) => {
          const files = Array.from(e.target.files ?? []);
          e.target.value = "";
          void put("attachment", MATERIAL, files);
        }}
      />
    </>
  );
}
