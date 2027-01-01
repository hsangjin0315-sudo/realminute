import { useEffect, useState } from "react";
import { config } from "../../lib/config.ts";
import { useStore } from "../../lib/store.ts";
import { Button } from "../../ui/button.tsx";
import { DynamicMenu } from "../../ui/dynamic-menu.tsx";
import { Field, Input } from "../../ui/field.tsx";
import { Segmented } from "../../ui/segmented.tsx";
import { PaneState } from "../../ui/status.tsx";
import { RemoteAccessDialog } from "../access/RemoteAccessDialog.tsx";
import { loadAuthorChoices } from "../note/options.ts";
import {
  STEP_TITLES, backStep, chooseAiWriting, chooseApiTranscription, chooseToolWriting, chooseLocalWriting, outboundNote, toolWriter, sendsDatabase, chooseDataDir, closeFirstRun, deleteApiKey, enterStep, firstRunStore, loadFirstRun, needsKeyInput, nextStep,
  recoverCorrupt, refreshTools, LOCAL_AI, chooseLocalAi, saveLocalAi, restartFirstRun, resumeFirstRun, resumeIndex, saveApiKey, setProfileDraft,
  chooseLocalTranscription, DEFAULT_LOCAL_AI_URL, setLocalAiDraft, skipAll, skipStep,
  alsoSendsNote, connectedWriters, disconnectWriter, writerLabel, type AiTool, type FirstRun,
} from "./first-run.ts";

const touch = "h-11 lg:h-8";

export function FirstRunDialog() {
  const run = useStore(firstRunStore);
  const [accessOpen, setAccessOpen] = useState(false);
  useEffect(() => { if (config.onboarding) void loadFirstRun(config.onboarding); }, []);
  const id = run.steps[run.index];
  const writers = connectedWriters(run.saved).join();
  useEffect(() => { if (run.saved) void loadAuthorChoices(); }, [writers, run.saved?.authoring_consent?.provider]);
  useEffect(() => { if (run.open) void enterStep(); }, [run.open, run.resume, id]);
  const last = run.index === run.steps.length - 1;
  const ready = !!run.saved && !run.corrupt;
  const skipAllButton = <Button variant="ghost" className="h-11 w-full text-fg-muted lg:h-8" disabled={run.busy} onClick={() => void skipAll()}>모두 건너뛰고 시작</Button>;
  return (
    <>
      <DynamicMenu
        open={run.open && !accessOpen}
        onOpenChange={(open) => { if (!open) closeFirstRun(); }}
        title="첫 설정"
        width={480}
        notice={run.error ? <PaneState kind="error">{run.error}</PaneState> : null}
        description={ready && !run.resume ? `${run.index + 1} / ${run.steps.length} · ${STEP_TITLES[id]}` : undefined}
        footer={!ready ? (
          <>
            {run.corrupt?.recoverable ? <Button variant="primary" className={touch} disabled={run.busy} onClick={() => void recoverCorrupt()}>새로 시작</Button> : null}
            <Button variant="secondary" className={`ml-auto ${touch}`} onClick={closeFirstRun}>닫기</Button>
          </>
        ) : run.resume ? (
          <>
            {skipAllButton}
            <Button variant="secondary" className={touch} disabled={run.busy} onClick={() => void restartFirstRun()}>처음부터</Button>
            <Button variant="primary" className={`ml-auto ${touch}`} disabled={run.busy} onClick={resumeFirstRun}>이어 하기</Button>
          </>
        ) : (
          <>
            {skipAllButton}
            {run.index > 0 ? <Button variant="ghost" className={touch} disabled={run.busy} onClick={backStep}>이전</Button> : null}
            <Button variant="secondary" className={`ml-auto ${touch}`} disabled={run.busy} onClick={() => void skipStep()}>건너뛰기</Button>
            <Button variant="primary" className={touch} disabled={run.busy} onClick={() => void nextStep()}>{last ? "마치기" : "다음"}</Button>
          </>
        )}
      >
        <div className="px-2 text-(length:--rm-size-control) leading-relaxed">
          {!ready ? null : run.resume ? <p className="py-2">{`하던 설정이 있습니다. 「${STEP_TITLES[run.steps[resumeIndex(run)]]}」 단계부터 이어 합니다.`}</p> : (
            <>
              {id === "setup" ? <SetupStep run={run} /> : null}
              {id === "ai" ? <AiStep run={run} /> : null}
              {id === "phone" ? (
                <>
                  <p className="pb-3 text-fg-muted">휴대폰과 다른 PC에서 웹 브라우저로 접속할 수 있게 합니다. 건너뛰면 아무것도 켜지 않습니다.</p>
                  <Button variant="secondary" className="h-11 w-full" onClick={() => setAccessOpen(true)}>다른 기기 접속 열기</Button>
                </>
              ) : null}
            </>
          )}
        </div>
      </DynamicMenu>
      <RemoteAccessDialog open={accessOpen} onOpenChange={setAccessOpen} />
    </>
  );
}

function SetupStep({ run }: { run: FirstRun }) {
  const storage = run.storage;
  if (!storage) return null;
  const desktop = typeof window !== "undefined" && !!window.realminuteDesktop;
  return (
    <>
      <p className="text-fg-muted">회의와 음성을 저장하는 폴더입니다.</p>
      <p className="mt-2 rounded-md bg-hover px-2.5 py-2 font-mono break-all">{storage.dir}</p>
      <p className="mt-1 text-fg-muted">{`남은 용량 ${(storage.free_bytes / 1024 ** 3).toFixed(1)}GB`}</p>
      {!storage.can_change ? (
        <p className="mt-2 text-fg-muted">회의, 로그인 계정이나 연결한 휴대폰이 있어 여기서는 바꿀 수 없습니다. 기존 회의는 자동으로 옮기지 않습니다.</p>
      ) : desktop ? (
        <>
          <Button variant="secondary" className="mt-3 h-11 w-full" disabled={run.busy} onClick={() => void chooseDataDir()}>폴더 바꾸기</Button>
          <p className="mt-1 text-fg-muted">바꾸면 앱을 다시 시작합니다. 지금 폴더의 파일은 옮기지 않습니다.</p>
        </>
      ) : <p className="mt-2 text-fg-muted">폴더 바꾸기는 Windows 설치 앱에서만 됩니다.</p>}
      <div className="mt-4 flex flex-col gap-3">
        <Field label="사용자 이름" htmlFor="first-run-name" hint="계정 메뉴에 보이는 이름입니다.">
          <Input id="first-run-name" maxLength={80} value={run.displayName} onChange={(e) => setProfileDraft({ displayName: e.target.value })} />
        </Field>
        <Field label="조직 이름" htmlFor="first-run-org" hint="새로 만드는 회의록 개요에 「작성 조직」으로 적습니다.">
          <Input id="first-run-org" maxLength={120} value={run.orgName} onChange={(e) => setProfileDraft({ orgName: e.target.value })} />
        </Field>
      </div>
    </>
  );
}

function AiStep({ run }: { run: FirstRun }) {
  const [key, setKey] = useState("");
  const mode = run.saved?.ai.transcription.mode ?? "local";
  const keys = run.keys;
  const shown = mode === "api" || run.wantsApi ? "api" : "local";
  const consent = run.saved?.authoring_consent ?? null;
  const byTool = toolWriter(consent?.provider);
  const writer = byTool?.name ?? "Gemini";
  const localAi = consent?.provider === LOCAL_AI;
  const connected = connectedWriters(run.saved);
  const also = alsoSendsNote(run.saved, run.sendsText);
  const writing = run.wantsAi ? "api" : run.wantsLocalAi || localAi ? "llm"
    : consent?.provider === "gemini" ? "api" : byTool ? "tool" : "local";
  const chooseWriting = (value: "local" | "llm" | "api" | "tool") => {
    if (value === "api") void chooseAiWriting();
    else if (value === "local") void chooseLocalWriting();
    else if (value === "llm") chooseLocalAi();
  };
  const choose = (value: "local" | "api") => void (value === "api" ? chooseApiTranscription() : chooseLocalTranscription());
  const tools = run.tools ?? [];
  const installedTools = tools.filter((tool) => tool.installed || connected.includes(tool.id));
  const otherTools = tools.filter((tool) => !installedTools.includes(tool));
  return (
    <>
      <p role="status" className="rounded-md bg-hover px-2.5 py-2 font-medium">
        {!run.sendsAudio && !run.sendsText && !also
          ? `외부로 나가는 데이터: 없음. 전사는 이 PC에서 합니다.${localAi ? " 회의록은 이 PC의 로컬 AI가 씁니다." : " AI 작성은 꺼져 있습니다."}`
          : `외부로 나가는 데이터: ${outboundNote(run)}${!run.sendsText ? (localAi ? " 회의록은 이 PC의 로컬 AI가 씁니다." : also ? "" : " AI 작성은 꺼져 있습니다.") : !run.sendsAudio ? " 전사는 이 PC에서 합니다." : ""}${also ? ` ${also}` : ""}`}
      </p>
      <section aria-label="전사 AI" className="mt-3">
        <h3 className="pb-1 font-semibold">전사 AI</h3>
        {!keys ? <PaneState kind="loading">확인하고 있습니다.</PaneState> : keys.supported ? (
          <>
            <Segmented label="전사 방식" value={shown} onChange={choose}
              options={[{ value: "local", label: "이 PC (로컬)" }, { value: "api", label: "API (Gemini)" }]} />
          </>
        ) : <p>이 PC에서 전사합니다. API(Gemini) 전사와 작성: {keys.reason}</p>}
        <p className="mt-1 text-fg-muted">구독으로 전사하는 방식은 지원하지 않습니다.</p>
      </section>
      <section aria-label="작성 AI" className="mt-3">
        <h3 className="pb-1 font-semibold">작성 AI</h3>
        <Segmented label="작성 방식" value={writing} onChange={chooseWriting}
          options={[{ value: "local", label: "AI 없이" }, { value: "llm", label: "로컬(보안)" },
            { value: "api", label: "API (Gemini)", hidden: !keys?.supported },
            { value: "tool", label: "구독 도구", hidden: !byTool }]} />
        {writing === "llm" ? (
          <details className="mt-2">
            <summary className="cursor-pointer text-fg-muted hover:text-fg">로컬 AI 주소와 모델 이름 직접 입력</summary>
            <LocalAiForm run={run} />
          </details>
        ) : null}
        <p className="mt-1">{localAi
          ? "이 PC의 로컬 AI가 회의록을 씁니다. 회의 내용은 이 PC 밖으로 나가지 않습니다."
          : consent
          ? sendsDatabase(run)
            ? `${writer}가 회의 이름·날짜·시간·성격, 장소, 참석자, 안건, 녹취록, 메모, 첨부 파일에서 읽은 글, 조직 이름, 연결한 데이터베이스 문서 발췌(최대 4건, 각 500자)로 회의록을 씁니다. 단추에 「외부 전송」이 보이고 누른 때에만 보냅니다.`
            : `${writer}가 회의 이름·날짜·시간·성격, 장소, 참석자, 안건, 녹취록, 메모, 첨부 파일에서 읽은 글, 조직 이름으로 회의록을 씁니다. 데이터베이스는 보내지 않습니다. 단추에 「외부 전송」이 보이고 누른 때에만 보냅니다.`
          : "AI 없이는 녹음을 글로 옮기기만 하고 회의록은 만들지 않습니다."}</p>
        {consent && run.dbConnected && !sendsDatabase(run) ? (
          <p className="text-fg-muted">연결한 데이터베이스를 참고하려면 「자료·연결 설정」에서 보내기를 허용하세요.</p>
        ) : null}
        {connected.length > 1 ? (
          <>
            <p className="mt-2 font-medium">연결한 작성 AI</p>
            <p className="text-fg-muted">회의마다 목록에서 고릅니다. 기본값과 이름은 「작성 AI 관리」에서 바꿉니다.</p>
            <ul>
              {connected.map((provider) => (
                <li key={provider} className="flex items-center justify-between gap-x-2">
                  <span>{writerLabel(provider)}</span>
                  <Button variant="ghost" className={touch} disabled={run.busy} onClick={() => void disconnectWriter(provider)}>연결 끊기</Button>
                </li>
              ))}
            </ul>
          </>
        ) : null}
        <p className="mt-2 font-medium">설치된 구독 도구 연결 (선택)</p>
        <p className="text-fg-muted">이 PC에 설치하고 로그인한 도구로 회의록을 씁니다. 기본은 꺼져 있습니다.</p>
        {!run.tools ? <PaneState kind="loading">도구를 찾고 있습니다.</PaneState> : (
          <ul className="mt-1">
            {installedTools.map((tool) => (
              <li key={tool.id} className="flex flex-wrap items-center justify-between gap-x-2">
                <span>{tool.name}</span>
                <span className="text-fg-muted">{consent?.provider === tool.id ? "작성에 쓰는 중" : connected.includes(tool.id) ? "연결됨" : toolState(tool)}</span>
                {connected.includes(tool.id) ? (
                  <Button variant="ghost" className={`w-full ${touch}`} disabled={run.busy} onClick={() => void disconnectWriter(tool.id)}>{tool.name} 끄기</Button>
                ) : tool.ready ? (
                  <Button variant="secondary" className={`w-full ${touch}`} disabled={run.busy} onClick={() => void chooseToolWriting(tool.id)}>{tool.name}로 작성 켜기</Button>
                ) : null}
                {tool.warning ? <p className="w-full text-fg-muted">{tool.warning}</p> : null}
              </li>
            ))}
          </ul>
        )}
        <details className="mt-1">
          <summary className="cursor-pointer text-fg-muted hover:text-fg">설치하지 않은 구독 도구 보기{otherTools.length ? ` (${otherTools.length})` : ""}</summary>
          {!run.tools ? <PaneState kind="loading">도구를 찾고 있습니다.</PaneState> : (
            <ul className="mt-1">
              {otherTools.map((tool) => (
                <li key={tool.id} className="flex flex-wrap items-center justify-between gap-x-2">
                  <span>{tool.name}</span>
                  <span className="text-fg-muted">{toolState(tool)}</span>
                </li>
              ))}
            </ul>
          )}
          <Button variant="ghost" className={`mt-1 ${touch}`} disabled={!run.tools} onClick={() => void refreshTools()}>다시 확인</Button>
        </details>
      </section>
      {needsKeyInput(run) ? (
        <form className="mt-3 flex flex-col gap-2" onSubmit={(e) => { e.preventDefault(); void saveApiKey(key).then((saved) => { if (saved) setKey(""); }); }}>
          <Field label="Gemini API 키" htmlFor="first-run-key" hint="이 PC의 내 Windows 계정(자격 증명 관리자)에 보관합니다. 전사와 작성이 같은 키를 씁니다.">
            <Input id="first-run-key" type="password" autoComplete="off" value={key} onChange={(e) => setKey(e.target.value)} />
          </Field>
          <Button variant="secondary" type="submit" className="h-11" disabled={run.busy || !key.trim()}>확인하고 저장</Button>
        </form>
      ) : null}
      {keys?.stored ? (
        <Button variant="ghost" className={`mt-1 ${touch}`} disabled={run.busy} onClick={() => void deleteApiKey()}>저장한 API 키 지우기</Button>
      ) : null}
    </>
  );
}

function LocalAiForm({ run }: { run: FirstRun }) {
  const { url, model } = run.localAiDraft ?? { url: run.localAi?.url ?? DEFAULT_LOCAL_AI_URL, model: run.localAi?.model ?? "" };
  return (
    <form className="mt-2 flex flex-col gap-2" onSubmit={(e) => { e.preventDefault(); void saveLocalAi(url, model); }}>
      <Field label="로컬 AI 주소" htmlFor="first-run-llm-url" hint="이 PC에서 켠 Ollama나 llama.cpp 서버의 주소입니다.">
        <Input id="first-run-llm-url" maxLength={200} value={url} onChange={(e) => setLocalAiDraft({ url: e.target.value, model })} />
      </Field>
      <Field label="모델 이름" htmlFor="first-run-llm-model">
        <Input id="first-run-llm-model" maxLength={200} value={model} onChange={(e) => setLocalAiDraft({ url, model: e.target.value })} />
      </Field>
      <Button variant="secondary" type="submit" className="h-11" disabled={run.busy || !url.trim() || !model.trim()}>확인하고 사용</Button>
    </form>
  );
}

function toolState(tool: AiTool) {
  if (tool.ready) return "설치됨 · 사용 가능";
  return tool.installed ? `설치됨 · ${tool.reason}` : tool.reason;
}
