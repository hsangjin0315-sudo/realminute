import { session } from "../../lib/csrf.ts";
import { forgetIntake } from "../../lib/intake.ts";
import { onLive, waitForServerSignOut } from "../../lib/live.ts";
import { forgetRecordingAccount } from "../../lib/offline-shell.ts";
import { sessionEnd, type SessionBlock } from "../../lib/session-end.ts";
import { buttonClass } from "../../ui/button.tsx";
import { allowUnload, closeState, giveUpStartedUpload, startedUploadUndelivered, stopRecording } from "../new/flow.ts";
import { flowStore } from "../new/flow-store.ts";
import { keepNoteOnDevice } from "../note/note-store.ts";
import { keepEditOnDevice } from "../workspace/edit-store.ts";

const COVER_ID = "session-end";
type Cover = SessionBlock | "leaving" | "checking" | "upload";
const MESSAGES: Record<Cover, string> = {
  checking: "로그인을 확인하고 있습니다.",
  upload: "로그인이 풀렸습니다. 올리던 파일을 이 기기에 저장할 때까지 이 창을 닫지 마세요. 올리기를 취소해도 원본 파일은 지워지지 않습니다.",
  leaving: "로그인이 풀렸습니다. 로그인 화면으로 이동합니다.",
  recording: "로그인이 풀렸습니다. 녹음은 계속됩니다. 녹음을 마치면 로그인 화면으로 이동합니다.",
  audio: "로그인이 풀렸습니다. 음성 저장을 확인할 때까지 이 창을 닫지 마세요.",
  text: "로그인이 풀렸습니다. 이 기기에 저장하지 못한 내용이 있으니 이 창을 닫지 마세요.",
};

let started = false;

export async function forgetAccountOnDevice(): Promise<void> {
  await forgetRecordingAccount();
  window.dispatchEvent(new Event("minutes-logout"));
  if (typeof BroadcastChannel === "function") {
    const channel = new BroadcastChannel("minutes-form-lock");
    channel.postMessage("lock");
    channel.close();
  }
  forgetIntake();
}

function blocker(): SessionBlock | null {
  const audio = closeState();
  if (audio === "recording") return "recording";
  if (audio === "unstored") return "audio";
  const note = keepNoteOnDevice();
  const edit = keepEditOnDevice();
  return note && edit ? null : "text";
}

function button(text: string, variant: "record" | "secondary", onclick: () => void): HTMLButtonElement {
  return Object.assign(document.createElement("button"), { type: "button", className: buttonClass({ variant }), textContent: text, onclick });
}

function uncover(): void {
  const screen = document.getElementById(COVER_ID) as HTMLDialogElement | null;
  screen?.close();
  screen?.remove();
}

function cover(blocked: SessionBlock | "checking" | null): void {
  let screen = document.getElementById(COVER_ID) as HTMLDialogElement | null;
  if (!screen) {
    screen = document.createElement("dialog");
    screen.id = COVER_ID;
    screen.setAttribute("aria-label", "다시 로그인");
    screen.setAttribute("aria-live", "polite");
    screen.addEventListener("cancel", (event) => event.preventDefault());
    document.body.append(screen);
    screen.showModal();
  }
  const state: Cover = blocked === "audio" && startedUploadUndelivered() ? "upload" : blocked ?? "leaving";
  const interruption = state === "recording" && flowStore.get().nativeInterruption;
  const message = interruption
    ? `로그인이 풀렸습니다. ${interruption} 녹음을 마치면 로그인 화면으로 이동합니다.`
    : MESSAGES[state];
  if (screen.dataset.state === state && screen.firstChild?.textContent === message) return;
  screen.dataset.state = state;
  screen.textContent = message;
  const recording = blocked === "recording" || (blocked === "checking" && closeState() === "recording");
  if (state === "leaving" || (state === "checking" && !recording)) return;
  const actions = document.createElement("div");
  actions.className = "mt-4 flex flex-wrap gap-2";
  if (recording) actions.append(button("녹음 마치기", "record", () => void stopRecording().catch(() => {})));
  if (state === "upload") actions.append(button("올리기 취소", "secondary", giveUpStartedUpload));
  if (state === "checking") {
    screen.append(actions);
    return;
  }
  const signIn = Object.assign(document.createElement("a"), {
    href: "/meetings", target: "_blank", rel: "noopener",
    className: buttonClass(), textContent: "새 창에서 로그인",
  });
  actions.append(signIn);
  screen.append(actions);
}

async function leave(): Promise<void> {
  window.addEventListener("pageshow", (event) => {
    if (event.persisted) location.replace("/meetings");
  });
  await Promise.all([forgetAccountOnDevice().catch(() => {}), session().userId ? waitForServerSignOut() : null]);
  allowUnload();
  location.replace("/meetings");
}

export function startSessionWatch(): void {
  if (started) return;
  started = true;
  const end = sessionEnd({
    loggingOut: () => !!document.getElementById("logout-status"),
    blocker,
    cover,
    uncover,
    leave: () => void leave(),
  });
  onLive((msg) => {
    if (msg.t === "session-checking") end.checking();
    else if (msg.t === "signed-out") end.signedOut();
    else if (msg.t === "hello") end.signedIn(String(msg.me?.id ?? ""), session().userId);
    else if (msg.t === "session-open") end.signedIn(String(msg.user ?? ""), session().userId);
  });
}
