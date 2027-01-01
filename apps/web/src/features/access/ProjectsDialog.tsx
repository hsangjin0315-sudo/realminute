import { useEffect, useRef, useState, type FormEvent } from "react";
import { askConfirm } from "../../lib/confirm.ts";
import { config } from "../../lib/config.ts";
import { errMsg } from "../../lib/api.ts";
import { toast } from "../../lib/toast.ts";
import { Button } from "../../ui/button.tsx";
import { Input, Select } from "../../ui/field.tsx";
import { Dialog } from "../../ui/overlay.tsx";
import { PaneState } from "../../ui/status.tsx";
import { loadProjectOptions } from "../note/options.ts";
import { personName } from "./access-labels.ts";
import {
  ambiguousIds,
  createProject,
  loadManagedProjects,
  removalWarning,
  setProjectCreator,
  setProjectMember,
  type ManagedProject,
  type ManagedProjects,
  type Member,
  type Person,
} from "./projects-api.ts";

const HINT = "text-(length:--rm-size-label) text-fg-muted";
const BOX = "flex flex-col gap-2 rounded-md border border-line bg-surface p-3";

function AddPerson({ label, people, taken, blocked, busy, onAdd }: {
  label: string;
  people: Person[] | null;
  taken: ReadonlySet<string>;
  blocked: ReadonlySet<string>;
  busy: boolean;
  onAdd: (id: string) => Promise<boolean>;
}) {
  const [value, setValue] = useState("");
  const submit = async (event: FormEvent) => {
    event.preventDefault();
    const id = value.trim();
    if (id && await onAdd(id)) setValue("");
  };
  return (
    <form className="flex flex-wrap items-center gap-2" onSubmit={(event) => void submit(event)}>
      {people ? (
        <Select aria-label={label} className="min-w-48 flex-1" value={value} onChange={(e) => setValue(e.target.value)}>
          <option value="">사람 고르기</option>
          {people.filter((p) => !taken.has(p.id)).map((p) => (
            <option key={p.id} value={p.id} disabled={blocked.has(p.id)}>{personName(p.id, p.name, config.developer)}</option>
          ))}
        </Select>
      ) : (
        <Input aria-label={label} className="min-w-48 flex-1" placeholder="계정 ID" autoComplete="off"
          value={value} onChange={(e) => setValue(e.target.value)} />
      )}
      <Button type="submit" variant="secondary" size="sm" disabled={busy || !value.trim()}>추가</Button>
    </form>
  );
}

export function ProjectsDialog({ open, onOpenChange }: { open: boolean; onOpenChange: (open: boolean) => void }) {
  const [data, setData] = useState<ManagedProjects | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [label, setLabel] = useState("");
  const reqSeq = useRef(0);

  const refresh = async () => {
    const seq = ++reqSeq.current;
    setError("");
    try {
      const next = await loadManagedProjects();
      if (seq === reqSeq.current) setData(next);
    } catch (err) {
      if (seq === reqSeq.current) setError(errMsg(err));
    }
  };

  useEffect(() => {
    if (!open) return;
    void refresh();
    return () => {
      reqSeq.current += 1;
    };
  }, [open]);

  const run = async (change: () => Promise<unknown>, done: string): Promise<boolean> => {
    setBusy(true);
    try {
      await change();
      toast(done);
      return true;
    } catch (err) {
      toast(errMsg(err), "warn");
      return false;
    } finally {
      await refresh();
      void loadProjectOptions();
      setBusy(false);
    }
  };

  const create = async (event: FormEvent) => {
    event.preventDefault();
    const name = label.trim();
    if (name && await run(() => createProject(name), "프로젝트를 만들었습니다.")) setLabel("");
  };

  const add = async (project: ManagedProject, id: string) => {
    const ok = await askConfirm({
      title: `「${project.label}」에 추가할까요?`,
      description: `지난 회의 ${project.meetings}건도 보이게 됩니다.`,
      confirmLabel: "추가",
    });
    return ok && run(() => setProjectMember(project.id, id, true), "프로젝트에 추가했습니다.");
  };

  const remove = async (project: ManagedProject, member: Member, view: ManagedProjects) => {
    const ok = await askConfirm({
      title: `「${project.label}」에서 제외할까요?`,
      description: removalWarning(member, view.me, view.admin),
      confirmLabel: "제외",
      danger: true,
    });
    if (ok) await run(() => setProjectMember(project.id, member.id, false), "프로젝트에서 제외했습니다.");
  };

  const blocked: ReadonlySet<string> = data && !data.admin && data.people ? ambiguousIds(data.people) : new Set();

  return (
    <Dialog
      open={open}
      onOpenChange={onOpenChange}
      wide
      title="프로젝트 관리"
      description="프로젝트의 구성원은 그 프로젝트의 회의를 보고 고칠 수 있습니다. 제외한 사람은 볼 수 없습니다."
      footer={<Button variant="secondary" size="sm" onClick={() => onOpenChange(false)}>닫기</Button>}
    >
      {error ? (
        <PaneState kind="error" onRetry={() => void refresh()}>{error}</PaneState>
      ) : !data ? (
        <PaneState kind="loading">프로젝트를 불러오는 중입니다.</PaneState>
      ) : (
        <div className="flex flex-col gap-4">
          <form className="flex flex-wrap items-center gap-2" onSubmit={(event) => void create(event)}>
            <Input aria-label="새 프로젝트 이름" className="min-w-48 flex-1" placeholder="새 프로젝트 이름" maxLength={80}
              autoComplete="off" value={label} onChange={(e) => setLabel(e.target.value)} />
            <Button type="submit" size="sm" disabled={busy || !label.trim()}>만들기</Button>
          </form>

          {data.projects.length === 0 ? <PaneState kind="empty">관리하는 프로젝트가 없습니다.</PaneState> : null}
          {data.projects.map((project) => (
            <section key={project.id} className={BOX} aria-label={project.label}>
              <h3 className="font-medium text-fg wrap-anywhere">{project.label} <span className={HINT}>회의 {project.meetings}건</span></h3>
              {project.members.length === 0 && project.hidden === 0 ? <p className={HINT}>구성원이 없습니다.</p> : null}
              <ul className="flex flex-col gap-1">
                {project.members.map((member) => (
                  <li key={member.id} className="flex flex-wrap items-center justify-end gap-2">
                    <span className="min-w-[min(100%,13rem)] flex-1 wrap-anywhere">{personName(member.id, member.name, config.developer)}{member.id === data.me ? " (나)" : ""}</span>
                    <Button variant="secondary" size="sm" disabled={busy} onClick={() => void remove(project, member, data)}>제외</Button>
                  </li>
                ))}
              </ul>
              {project.hidden ? <p className={HINT}>그 밖의 {project.hidden}명은 서버 관리자가 관리합니다.</p> : null}
              {data.people || data.admin ? (
                <AddPerson label={`${project.label}에 추가할 사람`} people={data.people} busy={busy} blocked={blocked}
                  taken={new Set(project.members.map((m) => m.id))} onAdd={(id) => add(project, id)} />
              ) : <p className={HINT}>구성원을 추가하려면 서버 관리자에게 요청하세요.</p>}
            </section>
          ))}
          {blocked.size ? <p className={HINT}>이름이 같거나 없는 사람은 서버 관리자에게 추가를 요청하세요.</p> : null}

          {data.creators ? (
            <section className={BOX} aria-label="프로젝트를 만들 수 있는 사람">
              <h3 className="font-medium text-fg">프로젝트를 만들 수 있는 사람</h3>
              <p className={HINT}>서버 관리자가 아니어도 프로젝트를 만들 수 있습니다. 만든 사람은 그 프로젝트의 구성원을 추가하고 제외할 수 있습니다.</p>
              <ul className="flex flex-col gap-1">
                {data.creators.map((person) => (
                  <li key={person.id} className="flex flex-wrap items-center justify-end gap-2">
                    <span className="min-w-[min(100%,13rem)] flex-1 wrap-anywhere">{personName(person.id, person.name, config.developer)}</span>
                    <Button variant="secondary" size="sm" disabled={busy}
                      onClick={() => void run(() => setProjectCreator(person.id, false), "만들기 권한을 삭제했습니다.")}>권한 삭제</Button>
                  </li>
                ))}
              </ul>
              <AddPerson label="만들기 권한을 줄 사람" people={data.people} busy={busy} blocked={blocked}
                taken={new Set(data.creators.map((c) => c.id))}
                onAdd={(id) => run(() => setProjectCreator(id, true), "만들기 권한을 추가했습니다.")} />
            </section>
          ) : null}
        </div>
      )}
    </Dialog>
  );
}
