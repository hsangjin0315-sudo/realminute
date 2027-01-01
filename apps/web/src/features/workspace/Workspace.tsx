// 선택한 회의의 회의록·녹취·대화 작업공간. PC는 두 칸(회의록 | 녹취·대화), 폰은 위쪽 전환 단추 한 줄로 한 칸씩 보인다.
// 문서가 주인공(왼쪽 넓게), 오른쪽 칸은 녹취와 대화를 작은 전환 단추로 오간다. 재생 막대는 노트 맨 아래(PastNote)에 붙는다.
import { useEffect, useLayoutEffect, useRef } from "react";
import { animate, useReducedMotion } from "motion/react";
import { WIKI_FEATURES } from "../../lib/config.ts";
import { useStore } from "../../lib/store.ts";
import { cn } from "../../lib/cn.ts";
import { Segmented, smoothTabSpring } from "../../ui/segmented.tsx";
import { reviewAnswerEntry, wsOp, wsStore } from "./workspace-store.ts";
import { editStore } from "./edit-store.ts";
import { ChatPane } from "./ChatPane.tsx";
import { NoteMemo } from "../note/NoteInfo.tsx";
import { noteStore } from "../note/note-store.ts";
import { pendingQuestionCount } from "./WorkProgress.tsx";
import { DocPane } from "./DocPane.tsx";
import { TranscriptPanel } from "./TranscriptPanel.tsx";
import { WikiDialog } from "./WikiDialog.tsx";
import { needsChat } from "./review-gate.ts";
import { noticeHost } from "../past/notice-host.ts";
import { effectiveSide, revealWorkspace, setSide, setTab, useDesktop, useReviewUi, type ReviewTab, type SideView } from "./review-ui.ts";

/** 답을 기다리는 질문이 있으면 대화 단추에 주황 개수 표시. */
function questionBadge(ws: ReturnType<ReturnType<typeof wsStore>["get"]>): { count: number; label: string } {
  const waiting = (ws.lastJobStage || ws.lastFetchStage) === "awaiting_answer";
  const count = waiting ? Math.max(1, pendingQuestionCount(ws)) : reviewAnswerEntry(ws)?.questions.length ?? 0;
  return { count, label: `답변이 필요한 질문 ${count}건` };
}

/** 폰의 전환 단추: 회의록 · 녹취 · 메모 · 대화. 메모는 고칠 수 있는 회의에만 둔다. 「대화」는 질문 답변과 수정 요청에 필요해 넷째로 둔다. */
export function ReviewTabs({ memoEnabled, memoCount }: { memoEnabled: boolean; memoCount: number }) {
  const ui = useReviewUi();
  const ws = useStore(wsStore());
  const tab: ReviewTab = !memoEnabled && ui.tab === "memo" ? "doc" : ui.tab;
  const qBadge = questionBadge(ws);
  const docNotice = useStore(noticeHost, (h) => !!ws.sid && h.sid === ws.sid && h.count > 0);
  return (
    <div className="sticky top-[calc(var(--app-top)+var(--note-toolbar-h,0px))] z-10 flex justify-center border-b border-line bg-canvas px-3 py-1.5 lg:hidden">
      <Segmented
        label="보기 전환"
        smooth
        value={tab}
        onChange={(v) => {
          setTab(v);
          if (v === "chat" && qBadge.count > 0) requestAnimationFrame(revealWorkspace);
        }}
        className="w-full max-w-md [&>button]:flex-1 [&>button]:justify-center [&_[data-segmented-label]]:flex-1 [&_[data-segmented-label]]:justify-center"
        options={[
          { value: "doc", label: "회의록", dot: docNotice && tab !== "doc" },
          { value: "transcript", label: "녹취" },
          { value: "memo", label: `메모${memoCount ? ` ${memoCount}` : ""}`, hidden: !memoEnabled },
          { value: "chat", label: "대화", dot: ws.unreadChat && tab !== "chat" && !qBadge.count, badge: qBadge },
        ]}
      />
    </div>
  );
}

const REVIEW_TABS: ReviewTab[] = ["doc", "transcript", "memo", "chat"];

export function Workspace({ memoEnabled = false }: { memoEnabled?: boolean } = {}) {
  const s = useStore(wsStore());
  const op = wsOp();
  const e = useStore(editStore());
  const ui = useReviewUi();
  const desktop = useDesktop();
  const stage = s.lastJobStage || s.lastFetchStage;
  const side: SideView = effectiveSide(ui.side, needsChat(stage) && s.work?.kind !== "transcript");
  const chatVisible = desktop ? side === "chat" : ui.tab === "chat";
  // 대화를 보고 있는지 알려 새 대화 표시(점)를 관리한다.
  useEffect(() => { op.setView(chatVisible ? "chat" : "doc"); }, [chatVisible, s.sid]);
  const memoCount = useStore(noteStore, (s) => s.blocks.filter((b) => b.text.trim()).length);
  const qBadge = questionBadge(s);
  // 직접 편집 중에는 오른쪽 칸을 접어 원문·미리보기 두 칸에 폭을 준다.
  const editing = e.open && e.sid === s.sid;
  const selected = desktop ? side : ui.tab;
  const docPane = useRef<HTMLDivElement>(null);
  const sidePane = useRef<HTMLDivElement>(null);
  const previous = useRef({ selected, desktop, sid: s.sid });
  const reduce = useReducedMotion();
  useLayoutEffect(() => {
    const was = previous.current;
    previous.current = { selected, desktop, sid: s.sid };
    if (reduce || editing || !s.visible || selected === was.selected || desktop !== was.desktop || s.sid !== was.sid) return;
    const pane = selected === "doc" ? docPane.current : sidePane.current;
    if (!pane) return;
    const direction = Math.sign(REVIEW_TABS.indexOf(selected) - REVIEW_TABS.indexOf(was.selected));
    const animation = animate(pane, { x: [24 * direction, 0], opacity: [0.35, 1] }, smoothTabSpring);
    return () => animation.cancel();
  }, [desktop, editing, reduce, s.sid, s.visible, selected]);

  if (!s.visible) return null;

  return (
    <section
      id="mtg-workspace-past"
      aria-label="대화와 회의록"
      className={cn(
        "mx-auto grid w-full scroll-mt-[calc(var(--app-top)+var(--note-toolbar-h,0px))] grid-cols-1 border-y border-line [--tabs-h:4rem] sm:[--tabs-h:3rem] lg:[--tabs-h:0px]",
        !editing && "overflow-x-clip lg:grid-cols-[minmax(0,1fr)_clamp(280px,24vw,360px)]",
      )}
    >
      <DocPane ref={docPane} />
      {editing ? null : (
        <div
          className={cn(
            "flex min-h-0 flex-col border-line bg-surface lg:border-l",
            "sticky top-[calc(var(--app-top)+var(--note-toolbar-h,0px)+var(--tabs-h))] h-[calc(100dvh-var(--app-top)-var(--note-toolbar-h,0px)-var(--tabs-h)-var(--player-h,0px))]",
            ui.tab !== "transcript" && ui.tab !== "chat" && !(memoEnabled && ui.tab === "memo") && "max-lg:hidden",
          )}
        >
          <div className="hidden h-12 shrink-0 items-center border-b border-line px-3 lg:flex">
            <Segmented
              label="오른쪽 칸 전환"
              smooth
              value={side}
              onChange={(v) => setSide(v)}
              options={[
                { value: "transcript", label: "녹취" },
                { value: "memo", label: `메모${memoCount ? ` ${memoCount}` : ""}`, hidden: !memoEnabled },
                { value: "chat", label: "대화", dot: s.unreadChat && side !== "chat" && !qBadge.count, badge: qBadge },
              ]}
            />
          </div>
          <div ref={sidePane} className="flex min-h-0 flex-1 flex-col">
            <TranscriptPanel
              shown={desktop ? side === "transcript" : ui.tab === "transcript"}
              className={cn("flex-1", side !== "transcript" && "lg:hidden", ui.tab !== "transcript" && "max-lg:hidden")}
            />
            {memoEnabled ? (
              <NoteMemo className={cn("min-h-0 flex-1 overflow-y-auto px-4 pb-6", side !== "memo" && "lg:hidden", ui.tab !== "memo" && "max-lg:hidden")} />
            ) : null}
            <ChatPane className={cn(side !== "chat" && "lg:hidden", ui.tab !== "chat" && "max-lg:hidden")} />
          </div>
        </div>
      )}
      {WIKI_FEATURES ? <WikiDialog /> : null}
    </section>
  );
}
