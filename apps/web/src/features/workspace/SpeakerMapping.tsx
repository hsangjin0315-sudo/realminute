// 화자 이름 대응: 녹취의 spk_N 라벨을 참석자 실명으로 바꾼다.
// 저장하면 녹취 화면·내려받기·회의록 작성 입력에 실명이 쓰인다.
// 후보는 참석자 칸에서 미리 가져온다.
import { useEffect, useId, useState } from "react";
import { ApiError, errMsg, getJSON, postJSON } from "../../lib/api.ts";
import { Button } from "../../ui/button.tsx";
import { PaneState } from "../../ui/status.tsx";
import { Input } from "../../ui/field.tsx";
import { pastStore } from "../past/past-store.ts";
import {
  distinctSpeakerKeys,
  fetchSpeakerMappingLoad,
  speakerLabel,
  speakerMappingSaveBody,
  type SpeakerMappingLoad,
  type TranscriptSegment,
} from "./transcript.ts";

interface InputsResponse {
  speaker_mapping?: unknown;
  participants_text?: unknown;
}

export function SpeakerMapping({
  sid,
  segments,
  onApplied,
}: {
  sid: string | null;
  segments: Pick<TranscriptSegment, "speaker" | "speaker_label">[];
  onApplied: () => void;
}) {
  const keys = distinctSpeakerKeys(segments);
  const [open, setOpen] = useState(false);
  const [load, setLoad] = useState<SpeakerMappingLoad | null>(null);
  const [loadFailed, setLoadFailed] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const [status, setStatus] = useState("");
  const [saving, setSaving] = useState(false);
  const listId = useId();

  useEffect(() => {
    setLoad(null);
    setLoadFailed(false);
    setStatus("");
    setOpen(false);
  }, [sid]);

  useEffect(() => {
    if (!open || load || loadFailed || !sid) return;
    let alive = true;
    fetchSpeakerMappingLoad(() =>
      getJSON<InputsResponse>(`/api/meetings/inputs?session_id=${encodeURIComponent(sid)}`),
    )
      .then((next) => {
        if (!alive) return;
        setLoad(next);
      })
      .catch((err) => {
        if (!alive) return;
        // 실패는 빈 대응과 다르다: 빈 표로 저장하면 기존 대응을 지우므로
        // 읽을 때까지 저장을 막고 다시 불러오기를 내놓는다.
        setStatus(`이름 대응을 불러오지 못했습니다: ${errMsg(err)}`);
        setLoadFailed(true);
      });
    return () => {
      alive = false;
    };
  }, [open, load, loadFailed, sid, attempt]);

  if (keys.length === 0) return null;

  const retry = () => {
    setStatus("");
    setLoadFailed(false);
    setAttempt((n) => n + 1);
  };

  const save = async () => {
    if (!sid) {
      setStatus("회의를 먼저 열어 주세요.");
      return;
    }
    const body = speakerMappingSaveBody(load);
    if (body === null) {
      setStatus("이름 대응을 먼저 불러온 뒤 저장하세요.");
      return;
    }
    setSaving(true);
    setStatus("");
    try {
      const revision =
        (pastStore.get().selected as { note_revision?: string } | null)?.note_revision ?? "";
      await postJSON(
        "/api/meetings/memo",
        { session_id: sid, speaker_mapping: body },
        { headers: { "X-Meeting-Revision": revision } },
      );
      setStatus("저장됨. 녹취에 실명이 표시됩니다.");
      onApplied();
    } catch (err) {
      setStatus(
        err instanceof ApiError && err.status === 412
          ? "다른 화면에서 메모가 바뀌었습니다. 회의를 다시 연 뒤 저장해 주세요."
          : `저장하지 못했습니다: ${errMsg(err)}`,
      );
    } finally {
      setSaving(false);
    }
  };

  return (
    <details
      className="border-b border-line px-3 py-1.5"
      onToggle={(e) => setOpen((e.target as HTMLDetailsElement).open)}
    >
      <summary className="cursor-pointer text-(length:--rm-size-control) text-fg-muted hover:text-fg">
        화자 이름 대응{keys.length ? ` (${keys.length}명)` : ""}
      </summary>
      <div className="flex flex-col gap-1.5 py-2">
        {load ? (
          keys.map((key) => (
            <label key={key} className="flex items-center gap-2 text-(length:--rm-size-control)">
              <span className="w-14 shrink-0 text-fg-muted">{speakerLabel(key)}</span>
              <Input
                aria-label={`${speakerLabel(key)} 실명`}
                className="h-8"
                list={listId}
                maxLength={50}
                autoComplete="off"
                placeholder="실명 입력"
                value={load.names[key] ?? ""}
                onChange={(e) =>
                  setLoad((prev) =>
                    prev ? { ...prev, names: { ...prev.names, [key]: e.target.value } } : prev,
                  )
                }
              />
            </label>
          ))
        ) : loadFailed ? (
          <PaneState kind="error" className="px-0" onRetry={retry}>이름 대응을 불러오지 못했습니다. 읽지 못한 채 저장하면 기존 대응이 지워질 수 있습니다.</PaneState>
        ) : (
          <PaneState kind="loading" className="px-0">이름 대응을 불러오는 중입니다.</PaneState>
        )}
        <datalist id={listId}>
          {(load?.candidates ?? []).map((name) => (
            <option key={name} value={name} />
          ))}
        </datalist>
        <div className="flex items-center gap-2">
          <Button variant="secondary" size="md" disabled={saving || !load} onClick={() => void save()}>
            {saving ? "저장 중…" : "이름 저장"}
          </Button>
          {status ? (
            <span role="status" className="text-(length:--rm-size-label) text-fg-muted">{status}</span>
          ) : null}
        </div>
      </div>
    </details>
  );
}
