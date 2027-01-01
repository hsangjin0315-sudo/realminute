import { useEffect, useState } from "react";
import { useStore } from "../../lib/store.ts";
import { Button } from "../../ui/button.tsx";
import { DynamicMenu } from "../../ui/dynamic-menu.tsx";
import { Field, Input } from "../../ui/field.tsx";
import { Segmented } from "../../ui/segmented.tsx";
import { PaneState } from "../../ui/status.tsx";
import {
  LOCAL_AI, deleteDatabase, firstRunStore, loadDatabaseStatus, loadWikiDir, openFirstRun, pickWikiDir, reconfirmDatabase,
  resetFirstRun, saveDatabase, saveWikiDir, sendsDatabase, setDatabaseDirty, testDatabase, toolWriter, type DatabaseInput, type FirstRun,
} from "./first-run.ts";
import { loadSourceFolder, sourceStore, type SourceFolder } from "./source-folder.ts";
import { SourceFolderSection } from "./SourceFolderSection.tsx";

type Tab = "wiki" | "source" | "db";

const EMPTY_DB_INPUT: DatabaseInput = { host: "", port: "5432", dbname: "", user: "", password: "" };

export function SettingsDialog({ open, onOpenChange }: { open: boolean; onOpenChange: (open: boolean) => void }) {
  const state = useSettingsContent(open);
  return (
    <DynamicMenu
      open={open}
      onOpenChange={onOpenChange}
      title="자료·연결 설정"
      width={480}
      notice={state.run.error ? <PaneState kind="error">{state.run.error}</PaneState> : null}
      footer={<Button variant="secondary" className="ml-auto h-11 lg:h-8" onClick={() => onOpenChange(false)}>닫기</Button>}
    >
      <SettingsContent state={state} />
    </DynamicMenu>
  );
}

export function useSettingsContent(active: boolean) {
  const run = useStore(firstRunStore);
  const source = useStore(sourceStore, (s) => s.source);
  const [tab, setTab] = useState<Tab>("wiki");
  const [wikiDraft, setWikiDraft] = useState<string | null>(null);
  const [dbInput, setDbInput] = useState<DatabaseInput>(EMPTY_DB_INPUT);
  useEffect(() => {
    const clear = () => {
      setWikiDraft(null);
      setDbInput(EMPTY_DB_INPUT);
      resetFirstRun();
    };
    window.addEventListener("minutes-logout", clear);
    return () => window.removeEventListener("minutes-logout", clear);
  }, []);
  useEffect(() => {
    if (!active) return;
    void loadWikiDir();
    void loadSourceFolder();
    void loadDatabaseStatus();
  }, [active]);
  const patchDbInput = (patch: Partial<DatabaseInput>) => {
    setDbInput((current) => ({ ...current, ...patch }));
    setDatabaseDirty(true);
  };
  return { run, source, tab, setTab, wikiDraft, setWikiDraft, dbInput, patchDbInput,
    resetDbInput: () => setDbInput(EMPTY_DB_INPUT) };
}

export type SettingsContentState = ReturnType<typeof useSettingsContent>;

export function SettingsContent({ state }: { state: SettingsContentState }) {
  const { run, source, tab, setTab, wikiDraft, setWikiDraft, dbInput, patchDbInput, resetDbInput } = state;
  return (
    <div className="px-2 text-(length:--rm-size-control) leading-relaxed">
      <Segmented label="설정 항목" value={tab} onChange={setTab} className="mb-4"
        options={[{ value: "wiki", label: "위키 폴더" }, { value: "source", label: "자료 폴더" }, { value: "db", label: "데이터베이스" }]} />
      {tab === "wiki" ? (
        <WikiFolder run={run} source={source} dir={wikiDraft ?? run.wikiDir} onChange={setWikiDraft}
          onSaved={() => setWikiDraft(current => current === wikiDraft ? null : current)} />
      ) : null}
      {tab === "source" ? (
        <SourceFolderSection searches={!!toolWriter(run.saved?.authoring_consent?.provider)}
          onChooseWriter={() => { void openFirstRun("ai"); }} />
      ) : null}
      {tab === "db" ? (
        <DataStep run={run} input={dbInput} onChange={patchDbInput} onReset={resetDbInput} />
      ) : null}
    </div>
  );
}

function WikiFolder({ run, source, dir, onChange, onSaved }: {
  run: FirstRun; source: SourceFolder | null; dir: string; onChange: (dir: string) => void; onSaved: () => void;
}) {
  const readConnected = !!source?.folder && source.state !== "unreachable";
  const writeStatus = !run.wikiDir ? "꺼짐" : run.wikiConnected ? "연결됨" : "연결 안 됨";
  return (
    <section aria-label="위키 폴더" className="flex flex-col gap-2">
      <h3 className="font-semibold">위키 폴더</h3>
      <p className="text-fg-muted">자료 참고는 회의록을 쓸 때 자료 폴더·위키에서 찾아보는 일이고, 위키 올리기는 확정한 회의록을 마크다운 파일로 넣는 일입니다. 두 연결은 따로 켭니다.</p>
      <dl aria-label="위키 연결 상태" className="grid grid-cols-2 gap-2 rounded-md bg-hover px-3 py-2">
        <div>
          <dt className="text-fg-muted">자료 참고(읽기)</dt>
          <dd>{readConnected ? "연결됨" : "연결 안 됨"}</dd>
        </div>
        <div>
          <dt className="text-fg-muted">위키 올리기(쓰기)</dt>
          <dd>{writeStatus}</dd>
        </div>
      </dl>
      {window.realminuteDesktop?.chooseWikiDir ? (
        <Button variant="secondary" className="h-11" disabled={run.busy} onClick={() => void pickWikiDir(onSaved)}>폴더 고르기</Button>
      ) : null}
      {run.wikiDir ? <p className="rounded-md bg-hover px-2.5 py-2 font-mono break-all">{run.wikiDir}</p> : null}
      <details>
        <summary className="cursor-pointer text-fg-muted hover:text-fg">경로 직접 입력</summary>
        <form className="mt-2 flex flex-col gap-2" onSubmit={(e) => { e.preventDefault(); void saveWikiDir(dir, onSaved); }}>
          <Field label="위키 폴더 경로" htmlFor="settings-wiki" hint="전체 경로를 적습니다.">
            <Input id="settings-wiki" maxLength={1000} value={dir} onChange={(e) => onChange(e.target.value)} />
          </Field>
          <Button variant="secondary" type="submit" className="h-11" disabled={run.busy || dir.trim() === run.wikiDir}>위키 폴더 저장</Button>
        </form>
      </details>
    </section>
  );
}

function DataStep({ run, input, onChange, onReset }: {
  run: FirstRun; input: DatabaseInput; onChange: (patch: Partial<DatabaseInput>) => void; onReset: () => void;
}) {
  if (run.saved?.authoring_consent?.provider === LOCAL_AI) {
    return <p className="text-fg-muted">로컬 AI 작성에는 아직 데이터베이스를 참고하지 않습니다.</p>;
  }
  if (!run.saved?.authoring_consent) {
    return (
      <>
        <h3 className="pb-1 font-semibold">데이터베이스(PostgreSQL)</h3>
        <p className="text-fg-muted">AI 작성을 켜야 데이터베이스를 참고합니다. 첫 설정에서 작성 AI를 고르세요.</p>
        <Button variant="secondary" className="mt-3 h-11 w-full" onClick={() => void openFirstRun()}>첫 설정 열기</Button>
      </>
    );
  }
  const db = run.db;
  if (!db) return run.error ? null : <PaneState kind="loading">확인하고 있습니다.</PaneState>;
  if (!db.supported) {
    return <p className="text-fg-muted">{db.reason}</p>;
  }

  const sharedNote = <p className="text-fg-muted">연결한 자료는 모든 사용자의 회의록 작성에 쓰일 수 있습니다. 프로젝트나 사람별로 나누지 않으니, 모두가 봐도 되는 자료만 연결하세요.</p>;
  const canSubmit = !run.busy && !!input.host.trim() && !!input.port.trim() && !!input.dbname.trim() && !!input.user.trim();

  return (
    <section aria-label="데이터베이스(PostgreSQL)" className="flex flex-col gap-3">
      <h3 className="font-semibold">데이터베이스(PostgreSQL)</h3>
      {db.stored ? (
        <>
          <p className="text-fg-muted">
            {sendsDatabase(run)
              ? "연결된 읽기 전용 PostgreSQL에서 최대 4건(각 500자)을 찾아 작성 AI에 참고 자료로 보냅니다."
              : "지금 작성 AI에는 데이터베이스 발췌를 보내지 않습니다."}
          </p>
          {sharedNote}
          {!sendsDatabase(run) ? (
            <Button variant="primary" className="h-11" disabled={run.busy} onClick={() => void reconfirmDatabase()}>지금 작성 AI에 보내기 허용</Button>
          ) : null}
          <dl className="rounded-md bg-hover px-3 py-2 text-fg">
            <div className="flex justify-between gap-2"><dt className="text-fg-muted">주소</dt><dd className="font-mono break-all">{`${db.host}:${db.port}`}</dd></div>
            <div className="flex justify-between gap-2"><dt className="text-fg-muted">데이터베이스</dt><dd className="font-mono break-all">{db.dbname}</dd></div>
            <div className="flex justify-between gap-2"><dt className="text-fg-muted">계정</dt><dd className="font-mono break-all">{db.user}</dd></div>
          </dl>
          {run.dbTestMessage ? (
            <PaneState kind={run.dbTestOk ? "empty" : "error"}>{run.dbTestMessage}</PaneState>
          ) : null}
          <div className="flex gap-2">
            <Button variant="secondary" className="h-11 flex-1" disabled={run.busy} onClick={() => void testDatabase()}>연결 시험</Button>
            <Button variant="ghost" className="h-11 flex-1" disabled={run.busy} onClick={() => void deleteDatabase()}>연결 끊기</Button>
          </div>
        </>
      ) : (
        <form
          className="flex flex-col gap-3"
          onSubmit={(e) => {
            e.preventDefault();
            void saveDatabase(input).then((saved) => {
              if (saved) onReset();
            });
          }}
        >
          <p className="text-fg-muted">
            RealMinute용 표(realminute_connect)를 만들어 둔 PostgreSQL만 연결됩니다. 표가 없으면 데이터베이스 담당자에게 요청하세요. 읽기 전용 계정을 쓰세요. 비밀번호는 이 PC의 내 Windows 계정에 보관합니다.
          </p>
          {sharedNote}
          <Field label="주소" htmlFor="settings-db-host">
            <Input id="settings-db-host" maxLength={255} value={input.host} onChange={(e) => onChange({ host: e.target.value })} />
          </Field>
          <Field label="포트" htmlFor="settings-db-port">
            <Input id="settings-db-port" inputMode="numeric" maxLength={5} value={input.port} onChange={(e) => onChange({ port: e.target.value })} />
          </Field>
          <Field label="데이터베이스 이름" htmlFor="settings-db-name">
            <Input id="settings-db-name" maxLength={63} value={input.dbname} onChange={(e) => onChange({ dbname: e.target.value })} />
          </Field>
          <Field label="계정" htmlFor="settings-db-user">
            <Input id="settings-db-user" maxLength={63} value={input.user} onChange={(e) => onChange({ user: e.target.value })} />
          </Field>
          <Field label="비밀번호" htmlFor="settings-db-password">
            <Input id="settings-db-password" type="password" autoComplete="off" maxLength={200} value={input.password} onChange={(e) => onChange({ password: e.target.value })} />
          </Field>
          {run.dbTestMessage ? (
            <PaneState kind={run.dbTestOk ? "empty" : "error"}>{run.dbTestMessage}</PaneState>
          ) : null}
          <div className="flex gap-2">
            <Button variant="secondary" type="button" className="h-11 flex-1" disabled={!canSubmit} onClick={() => void testDatabase(input)}>연결 시험</Button>
            <Button variant="primary" type="submit" className="h-11 flex-1" disabled={!canSubmit}>저장</Button>
          </div>
        </form>
      )}
    </section>
  );
}
