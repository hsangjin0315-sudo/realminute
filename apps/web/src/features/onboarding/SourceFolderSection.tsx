import { useEffect, useState } from "react";
import { useStore } from "../../lib/store.ts";
import { Button } from "../../ui/button.tsx";
import { Field, Input } from "../../ui/field.tsx";
import { Segmented } from "../../ui/segmented.tsx";
import { PaneState } from "../../ui/status.tsx";
import {
  connectFolder, disconnectFolder, folderStatus, importModelFile, loadSourceFolder, pickFolder, pickModelFile,
  setSemantic, setSourceDraft, sourceStore, unreadNotice, type SourceFolder,
} from "./source-folder.ts";

const POLL_MS = 2000;

export function SourceFolderSection({ searches, onChooseWriter }: { searches: boolean; onChooseWriter: () => void }) {
  const { source, draft, busy, error } = useStore(sourceStore);
  const connected = Boolean(source?.folder);
  useEffect(() => { void loadSourceFolder(); }, []);
  useEffect(() => {
    if (!connected) return;
    const timer = setInterval(() => void loadSourceFolder(), POLL_MS);
    return () => clearInterval(timer);
  }, [connected]);
  return (
    <section aria-label="자료 폴더" className="flex flex-col gap-2">
      <h3 className="font-semibold">자료 폴더</h3>
      <p className="text-fg-muted">HWP·HWPX·MD 문서가 든 폴더를 연결하면, 작성 AI가 회의록을 쓸 때 찾아봅니다. 문서 내용을 보내도 될지는 작성할 때 묻습니다.</p>
      {error ? <PaneState kind="error">{error}</PaneState> : null}
      {!source ? <PaneState kind="loading">확인하고 있습니다.</PaneState>
        : !source.supported ? <p className="text-fg-muted">{source.reason}</p>
        : (
          <>
            {searches ? null : (
              <>
                <p className="text-fg-muted">지금 작성 AI는 폴더를 찾아보지 않습니다. 구독 도구(Claude Code·Codex·opencode)로 작성할 때 찾아봅니다.</p>
                <Button variant="secondary" className="h-11" onClick={onChooseWriter}>작성 AI 고르러 가기</Button>
              </>
            )}
            {source.folder ? <Connected source={source} busy={busy} /> : (
              <>
                {window.realminuteDesktop?.chooseSourceDir ? (
                  <Button variant="secondary" className="h-11" disabled={busy} onClick={() => void pickFolder()}>폴더 고르기</Button>
                ) : null}
                <details>
                  <summary className="cursor-pointer text-fg-muted hover:text-fg">경로 직접 입력</summary>
                  <form className="mt-2 flex flex-col gap-2" onSubmit={(e) => { e.preventDefault(); void connectFolder(draft); }}>
                    <Field label="폴더 경로" htmlFor="settings-source">
                      <Input id="settings-source" maxLength={1000} value={draft} onChange={(e) => setSourceDraft(e.target.value)} />
                    </Field>
                    <Button variant="secondary" type="submit" className="h-11" disabled={busy || !draft.trim()}>연결</Button>
                  </form>
                </details>
              </>
            )}
          </>
        )}
    </section>
  );
}

function Connected({ source, busy }: { source: SourceFolder; busy: boolean }) {
  const unread = unreadNotice(source);
  const [modelPath, setModelPath] = useState("");
  const needsModel = source.state === "missing_model" || source.state === "failed" || source.state === "downloading";
  return (
    <>
      <p className="rounded-md bg-hover px-2.5 py-2 font-mono break-all">{source.folder}</p>
      <Segmented label="찾는 방식" value={source.semantic ? "meaning" : "words"}
        onChange={(value) => void setSemantic(value === "meaning")}
        options={[{ value: "words", label: "단어로 찾기" }, { value: "meaning", label: "뜻으로도 찾기" }]} />
      <p role="status">{folderStatus(source)}</p>
      {unread ? <p role="status" className="text-fg-muted">{unread}</p> : null}
      {needsModel ? (
        <details className="flex flex-col gap-2">
          <summary className="cursor-pointer text-fg-muted hover:text-fg">고급 · 오프라인 모델 파일 반입</summary>
          <p className="text-fg-muted">오프라인이라면 확인된 모델 파일을 직접 넣어 뜻 검색을 켤 수 있습니다.</p>
          <form className="flex flex-col gap-2" onSubmit={(e) => {
            e.preventDefault();
            void importModelFile(modelPath);
          }}>
            <Field label="모델 파일 경로" htmlFor="settings-model">
              <Input id="settings-model" maxLength={1000} value={modelPath}
                onChange={(e) => setModelPath(e.target.value)} />
            </Field>
            <Button variant="secondary" type="submit" className="h-11" disabled={busy || !modelPath.trim()}>모델 파일 반입</Button>
          </form>
          {window.realminuteDesktop?.chooseModelFile ? (
            <Button variant="secondary" type="button" className="h-11" disabled={busy}
              onClick={() => void pickModelFile()}>모델 파일 고르기</Button>
          ) : null}
        </details>
      ) : null}
      <p className="text-fg-muted">MD 문서는 원본에서 바로 찾습니다. HWP·HWPX 문서는 이 기기에서 변환한 뒤 찾습니다. 원본을 바꾸면 다시 변환할 때까지 검색에서 빠집니다.</p>
      {source.state === "unreachable" && window.realminuteDesktop?.chooseSourceDir ? (
        <Button variant="secondary" className="h-11" disabled={busy} onClick={() => void pickFolder()}>폴더 다시 고르기</Button>
      ) : null}
      <Button variant="ghost" className="h-11" disabled={busy} onClick={() => void disconnectFolder()}>연결 끊기</Button>
    </>
  );
}
