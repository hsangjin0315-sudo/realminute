import { useEffect, useRef, useState } from "react";
import { cn } from "../../lib/cn.ts";
import { askConfirm } from "../../lib/confirm.ts";
import { toast } from "../../lib/toast.ts";
import { Button } from "../../ui/button.tsx";
import { Select } from "../../ui/field.tsx";
import { Badge, PaneState } from "../../ui/status.tsx";
import { showOthers } from "../new/flow.ts";
import { formatAccessError, formatTimestamp } from "./access-store.ts";
import type { Person } from "./projects-api.ts";
import {
  assignOwner, deviceIntakes, loadUnassigned, receiveTemporary, type DeviceIntake, type UnassignedRecording,
} from "./unassigned.ts";

const LIST = "flex flex-col divide-y divide-line rounded-md border border-line bg-surface text-(length:--rm-size-control)";
const ROW = "flex flex-col gap-2 px-3 py-2.5 sm:flex-row sm:items-center sm:justify-between";
const MUTED = "text-(length:--rm-size-label) text-fg-muted";
const HEADING = "text-(length:--rm-size-control) font-medium text-fg";

const STATE = {
  receiving: { tone: "warn", label: "접수 중", hint: "녹음한 기기에서 접수를 마치면 주인을 지정할 수 있습니다." },
  received: { tone: "neutral", label: "주인 미지정", hint: "" },
  guest: { tone: "neutral", label: "게스트 녹음", hint: "" },
  damaged: { tone: "danger", label: "확인 필요", hint: "접수 상태를 읽지 못해 지정할 수 없습니다. 운영자에게 문의하세요." },
} as const;

type Loaded<T> = { kind: "loading" } | { kind: "error"; text: string } | { kind: "ready"; value: T };

const settled = <T,>(promise: Promise<T>, fallback: string): Promise<Loaded<T>> =>
  promise.then((value) => ({ kind: "ready" as const, value }), (err) => ({ kind: "error" as const, text: formatAccessError(err, fallback) }));

const recordedAt = (iso: string) => `${formatTimestamp(iso).slice(0, 16)} 녹음`;

export function UnassignedTab() {
  const [device, setDevice] = useState<Loaded<DeviceIntake[]>>({ kind: "loading" });
  const [server, setServer] = useState<Loaded<{ recordings: UnassignedRecording[]; accounts: Person[] }>>({ kind: "loading" });
  const [picked, setPicked] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState("");
  const seq = useRef(0);

  const refresh = async () => {
    const mine = ++seq.current;
    const [nextDevice, nextServer] = await Promise.all([
      settled(deviceIntakes(), "이 기기에 보관된 녹음을 읽지 못했습니다."),
      settled(loadUnassigned(), "주인 미지정 녹음을 불러오지 못했습니다."),
    ]);
    if (mine !== seq.current) return;
    setDevice(nextDevice);
    setServer(nextServer);
  };

  useEffect(() => {
    void refresh();
    return () => { seq.current += 1; };
  }, []);

  const act = async (id: string, work: () => Promise<unknown>, done: string) => {
    setBusy(id);
    try {
      await work();
      toast(done);
    } catch (err) {
      toast(formatAccessError(err), "warn");
    } finally {
      setBusy("");
      await Promise.all([refresh(), showOthers()]);
    }
  };

  const receive = async (row: DeviceIntake) => {
    const ok = await askConfirm({
      title: "이 임시 녹음을 접수할까요?",
      description: "녹음한 사람이 직접 로그인해 확인할 수 없을 때만 접수하세요.\n음성과 함께 적은 내용을 서버로 보내고, 서버가 모두 받은 것을 확인한 뒤 이 기기에서 지웁니다.\n접수해도 관리자는 이 녹음을 듣거나 내용을 볼 수 없습니다.",
      confirmLabel: "접수",
    });
    if (ok) await act(row.key, () => receiveTemporary(row.key), "임시 녹음을 접수했습니다. 아래에서 주인을 지정하세요.");
  };

  const assign = async (row: UnassignedRecording, account: Person) => {
    const ok = await askConfirm({
      title: "녹음 주인을 지정할까요?",
      description: `${recordedAt(row.recorded_at)}의 주인을 「${account.name}」 계정으로 지정합니다.\n지정하면 그 계정이 녹음을 듣고 관리합니다. 지정한 뒤에는 여기서 바꿀 수 없습니다.`,
      confirmLabel: "지정",
    });
    if (ok) await act(row.session_id, () => assignOwner(row.session_id, account.id), "녹음 주인을 지정했습니다.");
  };

  return (
    <div className="flex flex-col gap-5">
      <section className="flex flex-col gap-2" aria-labelledby="unassigned-device">
        <h3 id="unassigned-device" className={HEADING}>이 기기에 보관된 임시 녹음</h3>
        {device.kind === "loading" ? <PaneState kind="loading">이 기기의 녹음을 확인하는 중입니다.</PaneState>
          : device.kind === "error" ? <PaneState kind="error" onRetry={() => void refresh()}>{device.text}</PaneState>
          : device.value.length === 0 ? <PaneState kind="empty">이 기기에 접수할 임시 녹음이 없습니다.</PaneState>
          : (
            <ul className={LIST}>
              {device.value.map((row) => (
                <li key={row.key} className={ROW}>
                  <div className="flex min-w-0 flex-wrap items-center gap-2">
                    <p className="font-medium text-fg tabular-nums">{recordedAt(row.recordedAt)}</p>
                    <Badge tone={row.started ? "warn" : "neutral"}>{busy === row.key ? "보내는 중" : row.started ? "접수 중단" : "접수 전"}</Badge>
                  </div>
                  <Button variant="secondary" size="sm" className="self-end sm:self-auto" disabled={!!busy} onClick={() => void receive(row)}>
                    {row.started ? "다시 접수" : "접수"}
                  </Button>
                </li>
              ))}
            </ul>
          )}
      </section>

      <section className="flex flex-col gap-2" aria-labelledby="unassigned-server">
        <h3 id="unassigned-server" className={HEADING}>서버에 저장된 녹음</h3>
        {server.kind === "loading" ? <PaneState kind="loading">주인 미지정 녹음을 불러오는 중입니다.</PaneState>
          : server.kind === "error" ? <PaneState kind="error" onRetry={() => void refresh()}>{server.text}</PaneState>
          : server.value.recordings.length === 0 ? <PaneState kind="empty">주인을 지정할 녹음이 없습니다.</PaneState>
          : (
            <ul className={LIST}>
              {server.value.recordings.map((row) => {
                const state = STATE[row.state];
                const account = server.value.accounts.find((a) => a.id === picked[row.session_id]);
                return (
                  <li key={row.session_id} className={ROW}>
                    <div className="min-w-0 wrap-anywhere">
                      <div className="flex flex-wrap items-center gap-2">
                        <p className="font-medium text-fg tabular-nums">{recordedAt(row.recorded_at)}</p>
                        <Badge tone={state.tone}>{state.label}</Badge>
                      </div>
                      {row.state !== "guest" ? <p className={cn(MUTED, "tabular-nums")}>접수 번호 {row.session_id.replace("_unassigned", "")}</p> : null}
                      {state.hint ? <p className={MUTED}>{state.hint}</p> : null}
                    </div>
                    {row.state === "received" || row.state === "guest" ? (
                      <div className="flex min-w-0 items-center gap-2">
                        <Select aria-label="주인으로 지정할 계정" className="min-w-0 flex-1 sm:w-56" disabled={!!busy} value={account?.id ?? ""}
                          onChange={(e) => setPicked((now) => ({ ...now, [row.session_id]: e.target.value }))}>
                          <option value="">계정 선택</option>
                          {server.value.accounts.map((a) => <option key={a.id} value={a.id}>{a.name || a.id}</option>)}
                        </Select>
                        <Button variant="secondary" size="sm" disabled={!!busy || !account} onClick={() => { if (account) void assign(row, account); }}>
                          지정
                        </Button>
                      </div>
                    ) : null}
                  </li>
                );
              })}
            </ul>
          )}
      </section>
    </div>
  );
}
