import { useEffect } from "react";
import { useStore } from "../../lib/store.ts";
import { Button } from "../../ui/button.tsx";
import { refreshNoteInfo } from "../note/note-store.ts";
import { wikiPrivateProjectChanged, wikiPrivateStore, wikiPrivateView, withdrawFromWiki } from "../workspace/wiki-private.ts";
import { wsOp } from "../workspace/workspace-store.ts";
import { NOTICE_CONTROL, NoticeCard } from "./NoticeCard.tsx";
import { patchSession } from "./past-store.ts";

export function useWikiPrivate(sid: string, project: string): boolean {
  useEffect(() => {
    if (sid && wikiPrivateProjectChanged(sid, project)) void wsOp().refreshWikiStatus();
  }, [sid, project]);
  return useStore(wikiPrivateStore, (s) => s.sid === sid && (!!s.error || wikiPrivateView(s) !== null));
}

export function WikiPrivateNotice({ sid }: { sid: string }) {
  const state = useStore(wikiPrivateStore);
  const view = wikiPrivateView(state);
  if (state.sid !== sid || (!view && !state.error)) return null;
  const withdraw = () => void withdrawFromWiki(sid, (session) => {
    if (session) patchSession(session);
    refreshNoteInfo(sid);
    void wsOp().refreshWikiStatus();
  });
  return (
    <NoticeCard
      tone={state.error ? "danger" : "warn"}
      role={state.error ? "alert" : "status"}
      title={view?.title ?? state.error}
      desc={view ? [view.desc, state.error].filter(Boolean).join(" ") || undefined : undefined}
      detail={state.leftover && state.documents.length ? (
        <ul className="break-all">{state.documents.map((doc) => <li key={doc}>{doc}</li>)}</ul>
      ) : undefined}
      noMake
      actions={view?.button ? (
        <Button variant="secondary" size="sm" className={NOTICE_CONTROL} disabled={state.busy} onClick={withdraw}>
          {state.busy ? "위키에서 내리는 중…" : view.button}
        </Button>
      ) : undefined}
    />
  );
}
