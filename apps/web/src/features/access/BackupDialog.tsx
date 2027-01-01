import { useEffect, useState, type FormEvent, type ReactNode } from "react";
import { errMsg } from "../../lib/api.ts";
import { askConfirm } from "../../lib/confirm.ts";
import { toast } from "../../lib/toast.ts";
import { Button } from "../../ui/button.tsx";
import { DynamicMenu } from "../../ui/dynamic-menu.tsx";
import { Field, Input, Select } from "../../ui/field.tsx";
import { PaneState } from "../../ui/status.tsx";
import { formatTimestamp } from "./access-store.ts";
import {
  RUN_RESULTS, eraseMeeting, loadBackup, loadDeletedMeetings, loadSnapshots, meetingName, sendBackup,
  type BackupStatus, type DeletedMeeting, type Snapshot,
} from "./backup-api.ts";

const touch = "h-11 lg:h-8";

export function BackupDialog({ open, onOpenChange }: { open: boolean; onOpenChange: (open: boolean) => void }) {
  const [status, setStatus] = useState<BackupStatus | null>(null);
  const [snapshots, setSnapshots] = useState<Snapshot[]>([]);
  const [meetings, setMeetings] = useState<DeletedMeeting[]>([]);
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");

  const refresh = async () => {
    const next = await loadBackup();
    setStatus(next);
    const [saved, deleted] = await Promise.all([
      next.configured && next.available ? loadSnapshots() : [],
      next.available ? loadDeletedMeetings() : [],
    ]);
    setSnapshots(saved);
    setMeetings(deleted);
  };

  const work = async (label: string, job: () => Promise<unknown>) => {
    setBusy(label);
    setError("");
    try {
      await job();
    } catch (err) {
      setError(errMsg(err));
    }
    try {
      await refresh();
    } catch (err) {
      setError((shown) => shown || errMsg(err));
    }
    setBusy("");
  };

  useEffect(() => {
    if (open) void work("백업 상태를 확인하고 있습니다.", async () => {});
  }, [open]);

  const confirmed = async (label: string, question: Parameters<typeof askConfirm>[0]) => {
    const ok = await askConfirm(question);
    if (ok) setBusy(label);
    return ok;
  };

  const erase = (meeting: DeletedMeeting) => work("", async () => {
    const sent = await eraseMeeting(meeting, (name) => confirmed("완전히 삭제하고 있습니다. 끝날 때까지 저장이 잠시 멈춥니다.", {
      title: "회의를 완전히 삭제할까요?",
      description: `「${name}」을 휴지통과 모든 백업에서 지웁니다. 되돌릴 수 없습니다.`,
      confirmLabel: "완전 삭제",
      danger: true,
    }));
    if (sent) toast("휴지통과 백업에서 삭제했습니다.");
  });

  const off = !!busy || !status?.available;
  return (
    <DynamicMenu
      open={open}
      onOpenChange={onOpenChange}
      title="백업"
      description="매일 정한 시각에 다른 폴더로 백업합니다."
      width={480}
      notice={error ? <PaneState kind="error">{error}</PaneState> : busy ? <PaneState kind="loading">{busy}</PaneState> : null}
      footer={<Button variant="secondary" className={`ml-auto ${touch}`} onClick={() => onOpenChange(false)}>닫기</Button>}
    >
      {status ? (
        <div className="flex flex-col gap-5 px-2 text-(length:--rm-size-control) leading-relaxed">
          {status.available ? null : <PaneState kind="error">백업 도구(restic)를 찾지 못했습니다. 설치 상태를 확인하세요.</PaneState>}
          {status.pending_delete ? (
            <PaneState
              kind="error"
              retryLabel="삭제 마저 하기"
              onRetry={() => void erase({ id: status.pending_delete, title: "", deleted_at: null, in_trash: false })}
            >
              끝나지 않은 완전 삭제가 있습니다. 끝낼 때까지 복원할 수 없습니다.
            </PaneState>
          ) : null}
          <Setup
            key={`${status.dest}|${status.daily_at}`}
            status={status}
            off={off}
            onSave={(dest, dailyAt, key) => void work("백업 설정을 저장하고 있습니다.", async () => {
              await sendBackup({ action: "setup", dest, daily_at: dailyAt, key });
              toast("백업 설정을 저장했습니다.");
            })}
          />
          {status.configured ? (
            <>
              <Section title="지금 상태">
                <p className="text-fg-muted">
                  {status.last_success ? `마지막 백업 ${formatTimestamp(status.last_success)}` : "아직 마친 백업이 없습니다."}
                </p>
                {status.last_error ? <PaneState kind="error" className="px-0">{status.last_error}</PaneState> : null}
                <Button variant="primary" className={`${touch} self-start`} disabled={off}
                  onClick={() => void work("백업하고 있습니다. 끝날 때까지 저장이 잠시 멈춥니다.", async () => {
                    const { outcome } = await sendBackup({ action: "run" });
                    toast(RUN_RESULTS[outcome] ?? "백업을 마쳤습니다.", outcome === "deferred" ? "warn" : "ok");
                  })}>
                  지금 백업
                </Button>
              </Section>
              <Restore
                snapshots={snapshots}
                off={off || !!status.pending_delete}
                onRestore={(snapshot, target) => void work("", async () => {
                  const ok = await confirmed("복원하고 있습니다.", {
                    title: "이 백업을 복원할까요?",
                    description: `${target} 폴더에 그날의 자료를 풉니다. 지금 쓰는 자료는 바뀌지 않습니다. 복원한 자료에서는 휴대폰 연결과 로그인이 모두 끊깁니다. 복원 뒤 계정 상태를 확인하세요. 백업 이후 정지한 계정은 다시 사용 가능해집니다.`,
                    confirmLabel: "복원",
                  });
                  if (!ok) return;
                  await sendBackup({ action: "restore", snapshot, target });
                  toast("복원하고 파일을 확인했습니다.");
                })}
              />
            </>
          ) : null}
          <Section title="완전 삭제">
            {meetings.length ? (
              <ul className="flex flex-col divide-y divide-line rounded-md border border-line bg-surface">
                {meetings.map((meeting) => (
                  <li key={meeting.id} className="flex items-center gap-2 px-3 py-2">
                    <span className="min-w-0 flex-1 break-words">
                      {meetingName(meeting)}
                      <span className="block text-(length:--rm-size-label) text-fg-muted">
                        {meeting.in_trash ? "휴지통에 있음" : "백업에만 남음"}
                        {meeting.deleted_at ? ` · ${formatTimestamp(meeting.deleted_at)}` : ""}
                      </span>
                    </span>
                    <Button variant="danger" className={touch} disabled={off || !status.configured}
                      onClick={() => void erase(meeting)}>
                      완전 삭제
                    </Button>
                  </li>
                ))}
              </ul>
            ) : <p className="text-fg-muted">지운 회의가 없습니다.</p>}
          </Section>
        </div>
      ) : null}
    </DynamicMenu>
  );
}

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="flex flex-col gap-2">
      <h3 className="text-(length:--rm-size-body) font-semibold text-fg">{title}</h3>
      {children}
    </section>
  );
}

function Setup({ status, off, onSave }: {
  status: BackupStatus; off: boolean; onSave: (dest: string, dailyAt: string, key: string) => void;
}) {
  const [dest, setDest] = useState(status.dest);
  const [dailyAt, setDailyAt] = useState(status.daily_at || "03:00");
  const [key, setKey] = useState("");
  const submit = (event: FormEvent) => {
    event.preventDefault();
    onSave(dest.trim(), dailyAt, key);
    setKey("");
  };
  return (
    <Section title="설정">
      <form className="flex flex-col gap-3" onSubmit={submit}>
        <Field label="백업 폴더" htmlFor="backup-dest" hint={`자료 폴더(${status.source}) 밖의 다른 디스크를 권합니다.`}>
          <Input id="backup-dest" required autoComplete="off" className="min-h-11" value={dest}
            disabled={status.configured} onChange={(e) => setDest(e.target.value)} />
        </Field>
        <Field label="매일 백업 시각" htmlFor="backup-time">
          <Input id="backup-time" type="time" required className="min-h-11" value={dailyAt} onChange={(e) => setDailyAt(e.target.value)} />
        </Field>
        <Field label="복구 키" htmlFor="backup-key"
          hint={status.configured ? "바꾸지 않으면 비워 두세요." : "이 키를 잃으면 백업을 열 수 없습니다. 다른 곳에 적어 두세요."}>
          <Input id="backup-key" type="password" autoComplete="off" required={!status.configured} className="min-h-11"
            value={key} onChange={(e) => setKey(e.target.value)} />
        </Field>
        <Button type="submit" variant="secondary" className={`${touch} self-start`} disabled={off}>설정 저장</Button>
      </form>
    </Section>
  );
}

function Restore({ snapshots, off, onRestore }: {
  snapshots: Snapshot[]; off: boolean; onRestore: (snapshot: string, target: string) => void;
}) {
  const [chosen, setChosen] = useState("");
  const [target, setTarget] = useState("");
  const snapshot = snapshots.some((s) => s.id === chosen) ? chosen : snapshots[0]?.id ?? "";
  return (
    <Section title="복원">
      {snapshot ? (
        <form className="flex flex-col gap-3" onSubmit={(event) => { event.preventDefault(); onRestore(snapshot, target.trim()); }}>
          <Field label="복원할 날짜" htmlFor="backup-snapshot">
            <Select id="backup-snapshot" value={snapshot} onChange={(e) => setChosen(e.target.value)}>
              {snapshots.map((s) => <option key={s.id} value={s.id}>{`${s.day} (${formatTimestamp(s.time)} 백업)`}</option>)}
            </Select>
          </Field>
          <Field label="복원할 빈 폴더" htmlFor="backup-target">
            <Input id="backup-target" required autoComplete="off" className="min-h-11" value={target} onChange={(e) => setTarget(e.target.value)} />
          </Field>
          <Button type="submit" variant="secondary" className={`${touch} self-start`} disabled={off || !target.trim()}>복원</Button>
        </form>
      ) : <p className="text-fg-muted">복원할 백업이 아직 없습니다.</p>}
    </Section>
  );
}
