import { errMsg, getJSON, postJSON } from "../../lib/api.ts";
import { config } from "../../lib/config.ts";
import { createStore } from "../../lib/store.ts";

const URL_PATH = "/api/personal-devices";

export interface PhoneDevice {
  device_id: string;
  paired_at: number;
}

interface Snapshot {
  can_disable?: boolean;
  listener_enabled: boolean;
  listener_running?: boolean;
  devices: PhoneDevice[];
  pending: boolean;
  issue: string;
}

export interface PhoneQr {
  text: string;
  issue: string;
  expires: number;
}

export const phoneLinkStore = createStore<{
  loaded: boolean;
  enabled: boolean;
  canDisable: boolean;
  devices: PhoneDevice[];
  qr: PhoneQr | null;
  notice: string;
  busy: boolean;
  error: string;
}>({ loaded: false, enabled: false, canDisable: false, devices: [], qr: null, notice: "", busy: false, error: "" });

const set = phoneLinkStore.set;
let revision = 0;

const cancelCode = (issue: string) => postJSON(URL_PATH, { action: "cancel", issue }).catch(() => undefined);

export async function refreshPhoneLink(): Promise<void> {
  if (!phoneLinkStore.get().busy) await readStatus(++revision);
}

async function readStatus(visit: number): Promise<void> {
  const shown = phoneLinkStore.get().qr;
  try {
    const data = await getJSON<Snapshot>(URL_PATH);
    if (visit !== revision) return;
    const known = new Set(phoneLinkStore.get().devices.map((d) => d.device_id));
    set({
      loaded: true,
      error: "",
      canDisable: data.can_disable ?? !config.localAuth,
      enabled: data.listener_running ?? data.listener_enabled,
      devices: [...data.devices].sort((a, b) => a.paired_at - b.paired_at),
    });
    if (!shown || phoneLinkStore.get().qr !== shown) return;
    if (data.pending && data.issue === shown.issue) return;
    set({
      qr: null,
      notice: data.devices.some((d) => !known.has(d.device_id))
        ? "휴대폰을 연결했습니다."
        : "QR 코드를 더는 쓸 수 없습니다. 「QR 코드 보기」를 다시 누르세요.",
    });
  } catch (err) {
    if (visit === revision) set({ loaded: false, error: errMsg(err) });
  }
}

export function openPhoneLink(): Promise<void> {
  set({ loaded: false, canDisable: false, devices: [], qr: null, notice: "", busy: false, error: "" });
  return refreshPhoneLink();
}

export function closePhoneLink(): void {
  revision += 1;
  const { qr } = phoneLinkStore.get();
  set({ loaded: false, canDisable: false, qr: null });
  if (qr) void cancelCode(qr.issue);
}

async function act(run: (visit: number) => Promise<void>): Promise<void> {
  if (phoneLinkStore.get().busy) return;
  const visit = ++revision;
  set({ busy: true, notice: "", error: "" });
  let failure = "";
  try {
    await run(visit);
  } catch (err) {
    failure = errMsg(err);
  }
  if (visit !== revision) return;
  await readStatus(visit);
  if (visit === revision) set({ busy: false, error: failure || phoneLinkStore.get().error });
}

export function showPhoneQr(): Promise<void> {
  return act(async (visit) => {
    const issued = await postJSON<{ qr: string; issue: string; expires: number }>(URL_PATH, { action: "qr" });
    if (visit !== revision) return void cancelCode(issued.issue);
    set({ enabled: true, qr: { text: issued.qr, issue: issued.issue, expires: issued.expires } });
  });
}

export async function turnPhoneLinkOff(): Promise<void> {
  const { loaded, enabled, canDisable } = phoneLinkStore.get();
  if (!loaded || !enabled || !canDisable) return;
  await act(async (visit) => {
    await postJSON(URL_PATH, { action: "disable" });
    if (visit === revision) set({ enabled: false, qr: null });
  });
}

export async function revokePhone(deviceId: string): Promise<void> {
  const { loaded, devices } = phoneLinkStore.get();
  if (!loaded || !deviceId || !devices.some((device) => device.device_id === deviceId)) return;
  await act(async (visit) => {
    await postJSON(URL_PATH, { action: "revoke", device_id: deviceId });
    if (visit === revision) set({ notice: "선택한 휴대폰의 연결을 해제했습니다." });
  });
}
