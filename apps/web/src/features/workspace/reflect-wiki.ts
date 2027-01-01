import { askConfirm } from "../../lib/confirm.ts";
import { optionsStore } from "../note/options.ts";
import { wsOp, wsStore } from "./workspace-store.ts";

export async function reflectWiki(): Promise<void> {
  const st = wsStore().get();
  const waitsForApproval = (st.recovery?.action === "wiki_approve" || st.wikiApprovable) && !!st.wikiRequestId;
  if (optionsStore.get().access && !waitsForApproval) {
    const ok = await askConfirm({ title: "위키에 반영", description: "위키에 반영하면 모두가 볼 수 있게 됩니다.", confirmLabel: "반영" });
    const now = wsStore().get();
    if (!ok || now.sid !== st.sid || now.currentVersion !== st.currentVersion) return;
  }
  await wsOp().onWikiReflect();
}
