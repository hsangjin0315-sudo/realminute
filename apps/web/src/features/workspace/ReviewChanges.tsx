// 판본 선택 옆 「고친 곳 N」 칩과 목록 시트. 검토로 만든 판본에만 보인다.
import { Badge } from "@astryxdesign/core/Badge";
import { List, ListItem } from "@astryxdesign/core/List";
import { useEffect, useState } from "react";
import { FileDiff } from "lucide-react";
import { getJSON, errMsg, q } from "../../lib/api.ts";
import { Sheet } from "../../ui/sheet.tsx";
import { PaneState } from "../../ui/status.tsx";
import type { VersionRecord } from "../../types.ts";
import { findSectionHeading, groupChanges, parseReviewChanges, reviewedFrom, type ReviewChanges as Data } from "./review-changes.ts";

export function ReviewChanges({ sid, version, record }: { sid: string | null; version: number | null; record: VersionRecord | undefined }) {
  const of = reviewedFrom(record);
  const [data, setData] = useState<Data | null>(null);
  const [open, setOpen] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    setData(null);
    setError(null);
    setOpen(false);
    if (!sid || version == null || of == null) return;
    let alive = true;
    getJSON(`/api/meetings/minutes/review-changes?${q({ session_id: sid, version })}`)
      .then((d) => { if (alive) { setData(parseReviewChanges(d)); setError(null); } })
      .catch((err) => { if (alive) setError(errMsg(err)); });
    return () => { alive = false; };
  }, [sid, version, of, retry]);
  // 검토로 만든 판본이 아니면 칩도 오류도 두지 않는다.
  if (of == null) return null;
  // 목록을 불러오지 못하면 빈 것과 구분되는 사유와 다시 시도를 보인다.
  if (error) {
    return (
      <PaneState kind="error" className="basis-full px-0 py-1" onRetry={() => setRetry((n) => n + 1)}>고친 곳 목록을 불러오지 못했습니다. {error}</PaneState>
    );
  }
  // 고친 곳이 없으면 칩도 두지 않는다(검토가 바꾼 것이 없다는 뜻).
  if (!data || data.source === "none" || data.changes.length === 0) return null;
  const n = data.changes.length;
  const goTo = (section: string) => {
    const doc = document.querySelector(".minutes-doc:not(.share-brief)");
    const h = doc ? findSectionHeading(doc, section) : null;
    if (!h) return;
    setOpen(false);
    h.scrollIntoView({ behavior: "smooth", block: "start" });
  };
  return (
    <>
      <button
        type="button"
        aria-label={`검토가 고친 곳 ${n}군데`}
        title={`검토가 고친 곳 (v${data.of_version}→v${version})`}
        onClick={() => setOpen(true)}
        className="inline-flex h-8 cursor-pointer items-center gap-1 rounded-full border border-line px-2.5 text-(length:--rm-size-label) font-medium text-fg-muted hover:bg-hover max-sm:h-11 max-sm:min-w-11"
      >
        <FileDiff aria-hidden className="size-3.5" /><Badge label={String(n)} />
      </button>
      <Sheet
        open={open}
        onOpenChange={setOpen}
        title={`검토가 고친 곳 ${n}`}
        description={`v${data.of_version} → v${version}`}
        className="lg:w-[560px]"
      >
        {data.source === "diff" ? (
          <p className="mb-3 text-(length:--rm-size-label) text-fg-faint">유형 정보가 없는 이전 판본입니다.</p>
        ) : null}
        <div className="astryx-workspace flex flex-col gap-5">
          {groupChanges(data.changes).map((g) => (
            <section key={g.type}>
              {data.source === "reviewer" ? (
                <h3 className="mb-2 flex items-center gap-1.5 text-(length:--rm-size-label) font-semibold text-fg-muted">
                  {g.type || "그 밖"} <Badge label={String(g.items.length)} />
                </h3>
              ) : null}
              <List aria-label={g.type ? `${g.type} 고친 곳 목록` : "고친 곳 목록"} density="balanced" hasDividers>
                {g.items.map((c, i) => (
                  <ListItem
                    key={i}
                    onClick={() => goTo(c.section)}
                    label={(
                      <span className="block min-w-0 break-words whitespace-normal">
                        {c.section ? <span className="block text-(length:--rm-size-small) text-fg-faint">{c.section}</span> : null}
                        {c.after ? <span className="block text-(length:--rm-size-control) leading-relaxed text-fg">{c.after}</span> : null}
                      </span>
                    )}
                    description={(
                      <span className="block min-w-0 break-words whitespace-normal">
                        {c.before ? <span className="block text-(length:--rm-size-control) leading-relaxed text-fg-faint line-through">{c.before}</span> : null}
                        {c.reason ? <span className="mt-1 block text-(length:--rm-size-small) text-fg-muted">이유: {c.reason}</span> : null}
                      </span>
                    )}
                  />
                ))}
              </List>
            </section>
          ))}
        </div>
      </Sheet>
    </>
  );
}
