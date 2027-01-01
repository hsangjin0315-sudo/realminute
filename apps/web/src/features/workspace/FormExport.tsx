import { useEffect, useRef, useState } from "react";
import { initForms as init, engine, fill, inspect, restorePositions, sample, type Form } from "../../lib/hangul/index.ts";
import { pageFetch } from "../../lib/csrf.ts";
import { privateForms, browserStore, savedListMessage, signedIn, vault } from "./form-vault.ts";
import { Button } from "../../ui/button.tsx";
import {
  pending,
  recommend,
  localFonts,
  missingFonts,
  keys,
  localModel,
  propose,
  resolve,
  heldDates,
  snapshot,
  type Key,
} from "./form-rules.ts";

const demo = "# 가상 운영 회의\n2026-12-21\n일시: 2026-12-21 9시\n장소: 가상실\n참석자: 가상팀\n다음 회의에서 일정을 확인합니다.";
type Draft = {
  form: Form;
  rules: Key[];
  state: "draft" | "review" | "approved";
  accepted: number[];
  instructions: string[];
  model: "manual" | "device";
  options: { overflow?: number; font?: { from: string; to: string } };
  repeat?: number;
  version?: string;
};
function save(data: Uint8Array, name: string) {
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([data.slice()], { type: "application/hwp+zip" }));
  a.download = name + ".hwpx";
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 60000);
}
export default function FormExport({
  sid,
  version,
  variant,
  confirmed,
}: {
  confirmed: string;
  sid: string;
  version: number | null;
  variant: "main" | "external";
}) {
  const [fonts, setFonts] = useState<string[]>();
  const [draft, renderDraft] = useState<Draft>();
  const latest = useRef<Draft | undefined>(undefined);
  function setDraft(next: Draft | undefined) {
    latest.current = next;
    renderDraft(next);
  }
  const [body, setBody] = useState("");
  const [endAtBreak, setEndAtBreak] = useState(false);
  const [manual, setManual] = useState<Record<number, string>>({});
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState(false);
  const [list, setList] = useState<string[]>([]);
  const active = useRef(false);
  const alive = () => active.current;
  const [personal, setPersonal] = useState(false);
  const [phrase, setPhrase] = useState("");
  const account = useRef("");
  const [storage] = useState(() => vault(privateForms ?? browserStore, sessionIdentity, alive));
  const [generation, setGeneration] = useState(0);
  const epoch = useRef(0);
  const running = useRef(false);
  const saved = useRef(new WeakSet<Draft>());
  const picker = useRef<HTMLInputElement>(null);
  function clearPicker() {
    if (picker.current) picker.current.value = "";
  }
  const [refreshOwner, setRefreshOwner] = useState("");
  function reset() {
    running.current = false;
    setRefreshOwner("");
    setEndAtBreak(false);
    epoch.current++;
    storage.lock();
    account.current = "";
    setFonts(undefined);
    setPhrase("");
    setPersonal(false);
    setList([]);
    setDraft(undefined);
    setManual({});
    setBody("");
    setBusy(false);
    setMessage("");
    setGeneration(epoch.current);
  }
  useEffect(() => {
    active.current = true;
    setGeneration(epoch.current);
    const hidden = () => {
      if (document.hidden) reset();
    };
    const channel = typeof BroadcastChannel === "function" ? new BroadcastChannel("minutes-form-lock") : null;
    if (channel) channel.onmessage = reset;
    const logout = reset;
    window.addEventListener("pagehide", reset);
    window.addEventListener("minutes-logout", logout);
    document.addEventListener("visibilitychange", hidden);
    return () => {
      active.current = false;
      epoch.current++;
      storage.lock();
      channel?.close();
      window.removeEventListener("pagehide", reset);
      window.removeEventListener("minutes-logout", logout);
      document.removeEventListener("visibilitychange", hidden);
    };
  }, [storage]);
  const current = () => alive() && generation === epoch.current;
  function accountError() {
    reset();
    setMessage("로그인 계정을 다시 확인해 주세요.");
  }
  async function sessionIdentity() {
    const start = epoch.current;
    const id = await signedIn().catch(() => "");
    if (!alive() || start !== epoch.current) throw new Error();
    if (!id || id !== account.current) {
      accountError();
      throw new Error();
    }
    return id;
  }
  async function verify() {
    const id = await signedIn().catch(() => "");
    if (!current()) return false;
    if (!id || (account.current && account.current !== id)) {
      accountError();
      return false;
    }
    account.current = id;
    return true;
  }
  function run(job: () => Promise<void>) {
    if (!current() || running.current) return;
    running.current = true;
    setBusy(true);
    setMessage("");
    void init()
      .then(async () => {
        if (current() && (await verify()) && current()) await job();
      })
      .catch((e) => {
        if (current()) setMessage(e instanceof Error ? e.message : "파일 형식과 암호를 확인해 주세요.");
      })
      .finally(() => {
        if (current()) {
          running.current = false;
          setBusy(false);
        }
      });
  }
  async function refreshSaved(reopen = false) {
    const afterSave = !reopen;
    try {
      if (reopen && refreshOwner !== account.current) {
        accountError();
        return;
      }
      if (reopen) await storage.unlock();
      if (!current()) return;
      const ids = await storage.list();
      if (!current() || !(await verify()) || !current()) return;
      setPersonal(true);
      setRefreshOwner("");
      setList(ids);
      setMessage(savedListMessage(afterSave, true));
    } catch {
      if (!current()) return;
      const owner = account.current;
      reset();
      setRefreshOwner(owner);
      setMessage(savedListMessage(afterSave, false));
    }
  }
  function load(file?: File) {
    run(async () => {
      if (file && file.size > 8388608) throw new Error("8MB 이하의 파일을 선택해 주세요.");
      const form = await inspect(file ? new Uint8Array(await file.arrayBuffer()) : sample()).catch((error) => {
        if (error instanceof Error && /[가-힣]/.test(error.message)) throw error;
        throw new Error("HWP·HWPX 양식 파일을 읽지 못했습니다. 다른 파일을 선택해 주세요.");
      });
      if (!(await verify()) || !current()) return;
      setBody("");
      setManual({});
      setDraft({
        form,
        rules: form.slots.map(() => "custom"),
        state: "draft",
        accepted: [],
        instructions: form.slots.map(() => ""),
        options: {},
        model: "manual",
      });
    });
  }
  function restore(id: string) {
    clearPicker();
    run(async () => {
      const content = await storage.get(id, phrase).catch((error) => {
        if (current()) {
          reset();
          setMessage("로그인 계정과 양식 암호를 확인해 주세요.");
        }
        throw error;
      });
      if (!current()) return;
      setPhrase("");
      const stored = JSON.parse(content);
      const bytes = Uint8Array.from(atob(stored.bytes), (c) => c.charCodeAt(0));
      const form = await restorePositions({ ...stored.form, bytes });
      await fill(form, resolve(stored.rules, demo, {}), stored.repeat, stored.options);
      if (!(await verify()) || !current()) return;
      setDraft({ ...stored, form, state: "approved", version: id });
      setBody("");
      setManual({});
    });
  }
  function remap(source: Draft, rules: Key[]) {
    if (latest.current !== source) return;
    const retained = { ...manual };
    rules.forEach((rule, index) => {
      if (rule !== source.rules[index] || rule === "body" || rule === "empty") delete retained[index];
    });
    setManual(retained);
    setDraft({ ...source, rules, state: "draft", accepted: source.accepted.filter(i => rules[i] === source.rules[i]) });
  }
  const values = draft ? resolve(draft.rules, body || demo, body ? heldDates(draft.rules, manual, confirmed) : manual, endAtBreak) : [];
  const labels = draft?.form.slots.map((slot) => slot.label) ?? [];
  const proposals = recommend(labels, draft?.form.holds);
  const individual = draft ? pending(labels, draft.rules, [], draft.form.holds) : [];
  const unconfirmed = draft ? pending(labels, draft.rules, draft.accepted, draft.form.holds) : [];
  const approved = draft?.state === "approved";
  return (
    <fieldset disabled={busy} className="grid gap-2 px-2 py-2 text-(length:--rm-size-label)">
      <legend>내 양식 · 이 기기에서만 처리</legend>
      <p>빈 누름틀, 항목 옆 빈 셀과 한 줄 문단을 확인합니다. 병합 셀은 항목과 빈칸의 높이가 같아야 합니다.</p>
      <input
        key={generation}
        ref={picker}
        aria-label="내 양식 불러오기"
        className="w-full"
        type="file"
        accept=".hwp,.hwpx"
        onClick={clearPicker}
        onChange={(e) => {
          const f = e.target.files?.[0];
          if (f) load(f);
        }}
      />
      <Button variant="ghost" size="md" onClick={() => { clearPicker(); load(); }}>
        기본 견본으로 시작
      </Button>
      <label>
        <input
          type="checkbox"
          disabled={privateForms?.enabled === false}
          checked={personal}
          onChange={(e) => {
            if (!e.target.checked) {
              reset();
              return;
            }
            run(async () => {
              const ids = await storage.unlock().then(() => (current() ? storage.list() : [])).catch((error) => {
                if (current()) accountError();
                throw error;
              });
              if (!current()) return;
              setRefreshOwner("");
              if (!(await verify()) || !current()) return;
              setPersonal(true);
              setList(ids);
            });
          }}
        />{" "}
        나만 사용하는 기기에서 암호화 저장 허용
      </label>
      {personal ? (
        <label>
          양식 암호 (12자 이상)
          <input type="password" autoComplete="off" value={phrase} onChange={(e) => setPhrase(e.target.value)} />
        </label>
      ) : (
        <p>공용 기기에서는 양식을 저장하지 않습니다. 창을 숨기거나 로그아웃하면 입력을 지웁니다.</p>
      )}
      {refreshOwner && (
        <Button variant="ghost" size="md" onClick={() => run(() => refreshSaved(true))}>
          목록 새로고침
        </Button>
      )}
      {personal && list.length > 0 && (
        <select
          aria-label="승인한 양식 불러오기"
          value={draft?.version ?? ""}
          onChange={(e) => {
            if (e.target.value) restore(e.target.value);
          }}
        >
          <option value="">승인한 양식 선택</option>
          {list.map((id) => (
            <option key={id} value={id}>
              {id.slice(0, 19).replace("T", " ")} UTC
            </option>
          ))}
        </select>
      )}
      {draft && (
        <>
          <p>
            {approved ? "사용 가능" : draft.state === "review" ? "검토 중" : "초안"} ·{" "}
            {body ? "선택한 판본" : "가상 예시"}
          </p>
          <p>
            고정 머리말 {draft.form.fixed.join(" · ") || "없음"} · 로고 {draft.form.hasLogo ? "있음" : "없음"}
          </p>
          <p>원본 글꼴 {draft.form.fonts.join(", ")}. 이 글꼴이 없으면 설치하거나 기기 관리자에게 요청하세요.</p>
          <Button
            variant="ghost"
            size="md"
            onClick={() =>
              run(async () => {
                const installed = await localFonts();
                if (!current()) return;
                setFonts(installed);
              })
            }
          >
            설치 글꼴 확인
          </Button>
          {fonts && <p>누락 글꼴 {missingFonts(draft.form.fonts, fonts).join(", ") || "없음"}</p>}
          {draft.options.font && (
            <p>
              {draft.options.font.from} → {draft.options.font.to}
            </p>
          )}
          {!approved && fonts && (
            <label>
              대체 글꼴 미리보기
              <select
                value={draft.options.font ? JSON.stringify(draft.options.font) : ""}
                onChange={(e) => {
                  const font = e.target.value ? JSON.parse(e.target.value) : undefined;
                  setDraft({ ...draft, state: "draft", options: { ...draft.options, font } });
                }}
              >
                <option value="">원본 유지</option>
                {missingFonts(draft.form.fonts, fonts).map((from) => (
                  <optgroup label={from} key={from}>
                    {fonts.map((to) => (
                      <option key={to} value={JSON.stringify({ from, to })}>
                        {from} → {to}
                      </option>
                    ))}
                  </optgroup>
                ))}
              </select>
              <span style={{ fontFamily: draft.options.font?.to }}>가상 운영 회의 · 2026년</span>
            </label>
          )}
          {!approved && (
            <label>
              양식 분석
              <select
                value={draft.model}
                onChange={(e) =>
                  setDraft({ ...draft, model: e.target.value === "device" ? "device" : "manual", state: "draft" })
                }
              >
                <option value="manual">직접 지정</option>
                <option value="device">브라우저에 설치된 AI</option>
              </select>
            </label>
          )}
          {!approved && draft.model === "device" && (
            <Button
              variant="ghost"
              size="md"
              onClick={() =>
                run(async () => {
                  const suggestions = await propose(
                    draft.form.slots.map((s) => s.label),
                    true,
                    (names) => localModel(names, draft.instructions),
                  );
                  if (!(await verify()) || !current()) return;
                  if (latest.current !== draft) return;
                  remap(draft, draft.rules.map((r, i) =>
                    r === "empty" || draft.accepted.includes(i) ? r : suggestions[i] ?? r,
                  ));
                  setMessage("추천한 연결을 확인해 주세요. 모호한 항목은 직접 지정해 주세요.");
                })
              }
            >
              기기 AI에 항목명과 작성 지침만 주고 추천받기
            </Button>
          )}
          {draft.form.holds.map(({label,paragraph}) => (
            <p key={paragraph}>보류 · {paragraph}번 문단 · {label} 입력 범위를 확인한 뒤 양식에서 항목명 뒤에 콜론을 넣고 다시 불러오세요.</p>
          ))}
          {!approved && (
            <Button variant="ghost" size="md"
              disabled={!proposals.some((key,i) => key && draft.rules[i] === "custom" && !draft.accepted.includes(i) && !draft.instructions[i])}
              onClick={() => remap(draft, draft.rules.map((rule,i) =>
                rule === "custom" && !draft.accepted.includes(i) && !draft.instructions[i] ? proposals[i] ?? rule : rule))}>
              명확한 항목 한꺼번에 확인
            </Button>
          )}
          {draft.form.slots.map(({ label, position }, i) => (
            <div key={i} className="grid gap-1">
              <p>{position} · {proposals[i] ? "항목명 일치 · "+keys[proposals[i]!] + " 추천" : "중복 또는 새 항목 · 직접 지정"}</p>
              {!approved && proposals[i] && (
                <Button variant="ghost" size="md" onClick={() => remap(draft, draft.rules.map((rule,n) => n === i ? "empty" : rule))}>
                  {i+1}번 추천 거부하고 비우기
                </Button>
              )}
              <label>
                {i + 1}. {label}{" "}
                <select
                  value={draft.rules[i]}
                  disabled={approved}
                  onChange={(e) => {
                    const rules = draft.rules.slice();
                    rules[i] = e.target.value as Key;
                    remap(draft, rules);
                  }}
                >
                  {Object.entries(keys).map(([k, v]) => (
                    <option value={k} key={k}>
                      {v}
                    </option>
                  ))}
                </select>
              </label>
              {!approved ? (
                <>
                  <label>
                    작성 지침
                    <input
                      maxLength={300}
                      value={draft.instructions[i]}
                      onChange={(e) => {
                        const instructions = draft.instructions.slice();
                        instructions[i] = e.target.value;
                        setDraft({
                          ...draft,
                          state: "draft",
                          instructions,
                          accepted: draft.accepted.filter((n) => n !== i),
                        });
                      }}
                    />
                  </label>
                  {individual.includes(i) && (
                    <label>
                      <input
                        type="checkbox"
                        checked={draft.accepted.includes(i)}
                        onChange={(e) => {
                          const accepted = e.target.checked
                            ? [...draft.accepted, i]
                            : draft.accepted.filter((n) => n !== i);
                          setDraft({ ...draft, accepted, state: "draft" });
                        }}
                      />{" "}
                      {i + 1}번 연결 개별 확인
                    </label>
                  )}
                </>
              ) : (
                draft.instructions[i] && <p>{draft.instructions[i]}</p>
              )}
              {body && !["empty", "body"].includes(draft.rules[i]) ? (
                <textarea
                  aria-label={label + " 이번 회의 값"}
                  value={values[i]}
                  onChange={(e) => setManual({ ...manual, [i]: e.target.value })}
                />
              ) : (
                <p className="max-h-28 overflow-auto whitespace-pre-wrap break-all">{values[i] || "빈칸"}</p>
              )}
            </div>
          ))}
          <label>
            여러 줄 처리
            <select
              disabled={approved}
              value={draft.options.overflow === undefined ? (draft.repeat ?? -1) : -2 - draft.options.overflow}
              onChange={(e) => {
                const n = Number(e.target.value);
                setDraft({
                  ...draft,
                  state: "draft",
                  repeat: n < 0 ? -1 : n,
                  options: { ...draft.options, overflow: n < -1 ? -2 - n : undefined },
                });
              }}
            >
              <option value={-1}>긴 항목 전체 별지</option>
              {draft.form.slots.map((slot, i) =>
                slot.repeatable ? (
                  <option key={i} value={-2 - i}>
                    {slot.label} 첫 줄 유지 후 초과분 별지
                  </option>
                ) : null,
              )}
              {draft.form.slots.map((slot, i) =>
                slot.repeatable ? (
                  <option key={i} value={i}>
                    {i + 1}. {slot.label} 행 반복
                  </option>
                ) : null,
              )}
            </select>
          </label>
          <p>
            행 반복은 14자 이내의 줄을 최대 100행까지 표에 씁니다. 긴 줄부터는 뒤의 내용과 함께 별지로 옮기며 별지 표시도 한 행을 씁니다. 원본
            글꼴을 설치하고 한글에서 줄바꿈과 잘림을 확인해 주세요.
          </p>
          {!approved && (
            <Button
              variant="ghost"
              size="md"
              onClick={() =>
                run(async () => {
                  if (unconfirmed.length)
                    throw new Error(unconfirmed.map((i) => i + 1).join(", ") + "번 연결을 개별 확인해 주세요.");
                  const example = await fill(
                    draft.form,
                    resolve(draft.rules, demo, {}),
                    draft.repeat,
                    draft.options,
                  );
                  if (!(await verify()) || !current()) return;
                  if (latest.current !== draft) return;
                  save(example, "가상-예시");
                  setDraft({ ...draft, state: "review" });
                })
              }
            >
              가상 예시 파일로 검토
            </Button>
          )}
          {draft.state === "review" && (
            <>
              <p>
                고정 항목에 지난 회의 정보가 없는지 확인하세요.{" "}
                {personal ? "이 계정과 암호로만 양식을 다시 열 수 있습니다." : "이번 화면에서만 사용합니다."}
              </p>
              <Button
                variant="ghost"
                size="md"
                onClick={() =>
                  run(async () => {
                    if (!(await verify()) || !current()) return;
                    if (!personal) {
                      setDraft({ ...draft, state: "approved", version: "session" });
                      return;
                    }
                    if (phrase.length < 12) {
                      setMessage("양식 암호를 12자 이상 입력해 주세요.");
                      return;
                    }
                    const { bytes, ...form } = draft.form;

                    let binary = "";
                    for (const byte of bytes) binary += String.fromCharCode(byte);
                    const content = JSON.stringify({
                      bytes: btoa(binary),
                      form,
                      rules: draft.rules,
                      repeat: draft.repeat,
                      options: draft.options,
                      model: draft.model,
                      accepted: draft.accepted,
                      instructions: draft.instructions,
                    });
                    if (saved.current.has(draft)) return;
                    const id = await storage.put(content, phrase).catch((error) => {
                      if (current()) {
                        reset();
                        setMessage(error instanceof Error ? error.message : "로그인 계정을 다시 확인해 주세요.");
                      }
                      throw error;
                    });
                    if (!current()) return;
                    saved.current.add(draft);
                    setPhrase("");
                    setDraft({ ...draft, state: "approved", version: id });
                    setMessage("양식을 저장했습니다.");
                    await refreshSaved();
                  })
                }
              >
                {personal ? "연결 승인하고 새 버전 저장" : "이번 회의에만 승인"}
              </Button>
            </>
          )}
          {approved && (
            <Button
              variant="ghost"
              size="md"
              onClick={() => {
                setDraft({ ...draft, state: "draft", version: undefined });
                setBody("");
                setManual({});
              }}
            >
              복제해서 수정
            </Button>
          )}
          <Button
            variant="ghost"
            size="md"
            onClick={() =>
              run(async () => {
                const response = await pageFetch(snapshot(sid, version, variant), {
                  cache: "no-store",
                  redirect: "error",
                });
                if (!current()) return;
                if (response.status === 401 || response.status === 403 || response.redirected) {
                  accountError();
                  return;
                }
                if (!response.ok || !response.headers.get("content-type")?.startsWith("text/markdown"))
                  throw new Error("선택한 판본을 읽지 못했습니다.");
                const text = (await response.text()).replaceAll("\r\n", "\n");
                if (!(await verify()) || !current()) return;
                if (!text.trim()) throw new Error("빈 회의록입니다.");
                setEndAtBreak(false);
                setBody(text);
                setManual({});
              })
            }
          >
            판본 {version} {variant === "main" ? "기록용" : "제출용"} 미리보기
          </Button>
          {body.endsWith("\n") && approved && draft.rules.includes("body") && (
            <label>
              <input
                type="checkbox"
                checked={endAtBreak}
                onChange={(e) => setEndAtBreak(e.target.checked)}
              />{" "}
              이번 파일에서 마지막 줄바꿈 하나를 빈 문단으로 만들지 않기
            </label>
          )}
          {body && approved && (
            <Button
              variant="ghost"
              size="md"
              onClick={() =>
                run(async () => {
                  const output = await fill(draft.form, values, draft.repeat, draft.options);
                  if ((await verify()) && current())
                    save(
                      output,
                      `회의록-v${version}-${variant}-${draft.version?.slice(0, 33).replaceAll(":", "-")}-${engine}`,
                    );
                })
              }
            >
              이 값으로 HWPX 받기
            </Button>
          )}
        </>
      )}
      <span role="status">{busy ? "양식을 확인하고 있습니다." : message}</span>
    </fieldset>
  );
}
