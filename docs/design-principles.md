# Design principles

These are the principles behind the meeting screen (`apps/web/`). Use them to judge a screen change before proposing it. When two reasonable
designs remain, say so and let a person decide.

In short: **one place, visible, in people's words, reversible.**

## 1. One piece of information lives in one place

If the same thing shows in two places, the user first has to work out which one is right.

- The save state is shown in one place only, not in several corners.
- The minutes view does not repeat the header block or the attendee list that the info pane already shows.
- "Compare with transcript" was removed: the minutes and the transcript already sit side by side.

## 2. What the user is doing now is at the centre

The screen follows the moment.

- While recording, the meeting info collapses to one line and the memo takes the centre.
- After the meeting, the info pane is always open, empty fields included, so the user sees what is still missing.

## 3. A state the user cannot see is a state the user cannot trust

An automatic feature also shows its result.

- The meeting purpose is shown as a read-only row, and past meetings were classified so the feature can be checked.
- "Undecided" (the model could not tell) and "not classified yet" are shown differently.
- The player shows its state (loading, ready, playing, failed and so on) instead of silently not playing.

## 4. Speak to people in their words

Do not show machine records as they are. Show what a person needs to know.

- The review report dialog, which listed mechanical checks, was replaced by "the review changed N places": where, from
  what, to what, and why.
- A failure shows its cause and what to do next, not an error code.
- Name a place only when it changes what the user does. Use 「이 기기」, 「클라우드」 and 「서버」, and never 「클라우드 서버」,
  「회의 서버」 or 「클라우드 접수」. 「PC」 means only the computer that recorded.
- Say 「보내기」 for sending audio, 「음성」 for the audio on the device and 「운영자」 for the contact. The file feature keeps
  its button name, 「녹음 파일 올리기」.

## 5. A feature that lost its purpose is decided, not left alone

Neither keep it by default nor delete it by default. Write down why it was introduced, what it does now, and then
decide to drop it or revise it.

- The review report: introduced to show what the reviewer checked; now only mechanical lines; revised into the list of
  changes.
- Compare with transcript: introduced before the side-by-side layout; now redundant; dropped.

## 6. Icons over text, placement over explanation

Let position and shape carry the meaning instead of adding labels.

- Recording controls are icons only. AI edits to the meeting info are undone and redone with ↶ and ↷ alone.
- Fields put the name on the left and the value on the right.
- Taking a photo while recording adds a count to the camera button; it does not add a line to the memo.

## 7. Controls go where the hand is; phone and PC are equal

- On a phone, the recording controls sit at the bottom, within thumb reach.
- An action that must not be hit by mistake ("finish") is set apart, at the top right.
- The back control at the top left keeps recording and returns to the list; it never cancels.
- Touch targets are at least 44 px.
- The phone is not a reduced PC screen: every feature is available on both.

## 8. What the AI does is visible and reversible

Control comes before convenience.

- AI edits to the meeting info can be undone and redone.
- Values filled in after the fact are marked as such (for example `meeting_purpose_source: "backfill"`).
- Meeting photos are not passed to the writing or review models, even where they might help.

## 9. Judge on the real thing

Decide from screenshots of the running app with synthetic data, not from descriptions or drawn mock-ups. Mock-ups for a
decision are captures of a prototype built from the app itself.

A prototype the owner settled goes into the product as it is: its wording, places and behaviour. Where `main` moved
in the meantime, change the surroundings (a server sentence, the test that pins it) to match the prototype. Say so
before departing from it.

## UI·UX 참고 및 활용

화면과 상호작용을 작업할 때마다 [Astryx](https://astryx.atmeta.com/)의 컴포넌트와 [DesignBookmark Motion](https://designbookmark.com/motion)의 모션을 확인하고, 해당 작업에 맞는 패턴을 가져와 활용한다. 기존 공용 부품과 일관성을 살피고, 제품의 글꼴·색상·라이트·다크 및 접근성 기준에 맞춘다. 동작 줄이기 설정에서도 선택·진행·완료 상태를 알 수 있어야 한다.

## 알림과 안내 문구

사용자가 이해하고 행동할 수 있도록 명확하고 간결하게 쓰며 같은 대상에는 같은 용어를 쓴다. 오류는 일어난 일과 확인된 원인, 사용자가 할 수 있는 다음 행동을 알린다. 빈 상태는 무엇이 비어 있는지와 시작 방법을, 확인 창은 실행할 동작과 그 결과를 밝힌다. 버튼 이름은 실제 동작과 일치시킨다.

### 알림의 성격과 자리

알림은 성격에 따라 아래 다섯 가지 중 하나로 보인다. 새 모양이나 새 자리를 만들지 않는다.

| 성격 | 보이는 곳 | 쓰는 부품 |
| --- | --- | --- |
| 되돌릴 수 없는 일 직전, 답해야 넘어가는 확인 | 모달 | `askConfirm` |
| 이 회의에 할 일이 남았거나 진행 중 | 회의록 칸 맨 위 알림 한 장 | `NoticeCard`, `NotificationStack` |
| 방금 한 일의 결과, 더 할 일 없음 | 토스트 | `toast` |
| 회의와 상관없이 앱·기기 전체에 걸린 상태 | 맨 위 띠 한 줄 | `GlobalNotices`, `AppStrip` |
| 그 칸·그 입력에만 해당 | 그 자리 글 한 줄 | `PaneState`, `NoticePlace` |

녹음 도크와 목록 배지는 알림이 아니라 상태 표시다. 도크에는 이 자리의 녹음에 관한 것만 둔다. 작업 기록은 알림과 섞지 않는다.

### 알림의 집

- 모든 알림은 집이 하나다. 집은 회의이거나 「이 기기에 남은 녹음」이다.
- 집은 목록에서 언제나 갈 수 있다. 알림이 있는 회의는 목록 줄에 표시하고, 검색·필터로 줄이 없는 회의는 목록 맨 위에 줄을 세운다.
- 맨 위 띠의 알림은 집을 가리킬 뿐이다. 닫아도 집과 목록 표시는 남고, 그 집에 들어가면 맨 위에서 사라져 같은 알림이 두 번 보이지 않는다.
- 집이 없는 알림(새 버전, 다시 연결됨)에는 닫기가 없다.
- 「오프라인 모드」 띠는 다른 알림과 따로 항상 보인다.

알림을 더하거나 옮기기 전에 그 알림마다 세 가지를 적는다. 닫으면, 다른 알림에 가려지면, 다른 화면에 있으면 어디서 다시 보이는가. 답이 없는 칸이 있으면 맨 위 띠가 그 일의 유일한 입구라는 뜻이니 집부터 정한다.

### 정한 말

- 평소 흐름에서는 장소를 말하지 않는다. 사람이 할 일이 달라질 때만 「이 기기」, 「클라우드」, 「서버」 세 단어로 말한다. 「PC」는 녹음한 컴퓨터에만 쓴다.
- 사람이 하는 동작은 「보내기」, 기기의 음성은 「음성」, 담당자는 「운영자」로 쓴다.
- 설정은 「첫 설정」(3단계: 「기본 설정」·「AI 고르기」·「다른 기기 접속」)과 상단 계정 메뉴의 「자료·연결 설정」(「위키 폴더」·「자료 폴더」·「데이터베이스」)으로 나누고, 위키는 「자료 참고(읽기)」와 「위키 올리기(쓰기)」로 구분한다.
- 끊김은 무엇이 끊겼는지로 쓴다. 서버가 녹음을 받지 못하면 「녹음 업로드가 N째 끊겼습니다」의 활용형으로, 짧은 자리는 「녹음 업로드 끊김 · N째」, 배지는 「업로드 끊김」으로 쓴다. 마이크나 공유한 소리가 들어오지 않으면 어떤 소리가 들어오지 않는지 쓴다.
- 서버에 닿지 않는 상태의 띠는 「오프라인 모드」다.

아래 표의 말은 화면 문구에 쓰지 않는다. 저장소 규칙 검사가 이 표의 첫 칸을 읽어, 주석이 아닌 곳에 그 말이 있으면 실패한다. 말을 새로 정하면 이 표에 줄을 더한다.

<!-- retired-words -->
| 쓰지 않는 말 | 대신 쓰는 말 |
| --- | --- |
| 클라우드 서버 | 클라우드 |
| 회의 서버 | 서버 |
| 클라우드 접수 | 클라우드 |
| 신호 끊김 | 녹음 업로드 끊김 |
| 신호가 끊 | 녹음 업로드가 끊겼습니다 |
| 녹음 신호 | 녹음 업로드 |
| 감사 기록 | 권한 사용 기록 |
| 접근·감사 | 접근 권한 |
<!-- /retired-words -->

## 10. 글꼴과 글자 크기

[공용 타이포그래피](../apps/web/src/typography.css)에서 글꼴·크기·굵기·기본 행간을 관리한다. Tailwind와 Astryx가 같은 글꼴과 행간 토큰을 쓴다. 한국어 화면에는 제품이 제공하는 Pretendard Variable을 쓰고, 글꼴이 늦게 로드되거나 사용할 수 없으면 기기의 한글 고딕 글꼴로 표시한다. 시각과 녹음 시간에는 고정폭 글꼴과 숫자를 쓴다.

| 화면에서의 역할 | 기본 크기 | 굵기·행간 |
| --- | --- | --- |
| 회의 화면 제목 | 22px | 600 |
| 목록 제목 | 13px | 500 |
| 앱 본문·안내 | 14px | 400 · 1.55 |
| 회의록 본문 | 15px | 400 · 1.75 |
| 회의록 절 제목 | 16px | 650 · 본문 행간 |
| 보조 정보·필드 이름·상태 | 12px | 400 또는 500 |
| 버튼·입력 | 13px 기본 | 공용 부품의 크기와 굵기 사용 |
| 터치 기기의 입력칸 | 16px 이상 | iOS 가 누를 때 화면을 확대하지 않는 크기 |
| 타이머 | 14px 기본 · 녹음 중 큰 표시 18px | 500 · 고정폭 |

표는 루트 글자 크기 16px에서 측정한 값이다. 크기는 `rem` 토큰으로 두어 사용자 글자 확대에 따라 커지게 한다. 작은 배지, 아바타, 녹음 레벨 표시는 해당 용도의 토큰을 쓴다. 제목·목록·레이블은 `type-title`, `type-list-title`, `type-label`을 쓰고, 크기만 지정할 때는 `text-(length:--rm-size-…)`로 공용 토큰을 참조한다.

`npm --prefix apps/web run lint:typography`는 제품 소스에서 `text-[13px]` 같은 임의 크기, `font-[650]` 같은 임의 굵기, 인라인 스타일 및 CSS의 글꼴 직접 지정을 찾는다. 공용 토큰과 Tailwind 표준 굵기 유틸리티를 사용한다. 웹 빌드에도 포함된다. `npm --prefix apps/web run test:typography`는 빌드 후 Chromium에서 한글 글꼴 로드, 대표 화면의 글자 크기·굵기·행간과 좁은 화면의 줄바꿈을 확인한다. WebKit이 설치된 환경에서 `REALMINUTE_TYPOGRAPHY_BROWSER=chromium,webkit`을 붙이면 WebKit의 글꼴 로드, 목록과 녹음 준비도 검사한다. WebKit의 회의 상세와 회의록 본문은 로컬 회의 API에 합성 데이터를 넣고 확인한다.

## 색상 토큰

색상값과 라이트·다크 조합은 [웹 CSS](../apps/web/src/app.css)의 `--c-*`에서 관리한다. 기존 UI와 Astryx 테마는 용도에 맞는 토큰을 `var()`로 참조한다. 토큰을 바꾸면 해당 값을 쓰는 모든 요소에 반영된다. 기본색과 옅은 배경색이 별도 값으로 선언된 경우에는 각각 확인한다.

| 제품에서의 의미 | RealMinute 토큰 | Astryx에 연결하는 방법 |
| --- | --- | --- |
| 무채색 · 「새 회의」 같은 기본 동작 | `--c-inverse`, `--c-inverse-fg` | 배경과 글자 대비를 함께 유지한다. 색 연결은 해당 기본 동작 부품에 적용한다. |
| 청록 · 링크와 키보드 초점 | `--c-brand`, `--c-brand-soft` | 공용 강조색과 부드러운 배경에 연결한다. |
| 노랑 · 유의사항 | `--c-warn`, `--c-warn-soft` | `--color-warning: var(--c-warn)`과 `--color-warning-muted: var(--c-warn-soft)`로 연결한다. 유의사항 `Banner`의 본문색은 `--color-on-warning-muted: var(--c-fg)`로 연결한다. |
| 빨강 · 녹음 시작·재개와 녹음 상태 | `--c-rec`, `--c-rec-soft` | 녹음 컨트롤과 상태 표시 범위에서 이 값을 쓴다. Astryx 버튼을 쓸 때도 해당 녹음 부품에 한해 연결한다. |
| 빨강 · 오류와 삭제 | `--c-danger` | Astryx의 오류·삭제 강조색은 `--color-error: var(--c-danger)`로 연결한다. |

색을 바꾸기 전에 사용처를 확인한다. 현재 `--c-rec-soft`는 일부 오류 배경에도 쓰이고, `--c-warn-soft`는 회의록의 `<mark>`에도 쓰인다. 한 용도의 색만 바꿔야 하면 그 사용처의 의미부터 분리한다. [오류 배경](../apps/web/src/ui/status.tsx) · [회의록 강조](../apps/web/src/app.css)

라이트·다크에서 유의사항의 글자 대비, 녹음 버튼과 오류·삭제의 구분을 확인한다. 경고와 녹음 상태는 한국어 문구나 접근 가능한 이름으로도 확인할 수 있어야 한다. [Astryx 공개 토큰](https://astryx.atmeta.com/docs/tokens)

## 모션 원칙

같은 동작에는 화면이 달라도 같은 반응을 준다. 버튼 피드백, 메뉴·대화상자 열기와 닫기, 탭 선택은 공용 부품에서 지속 시간과 움직임을 관리한다. CSS로 구현한 효과는 공용 CSS 토큰을 쓰고, Motion 전환은 해당 공용 부품의 설정을 재사용한다. [공용 CSS](../apps/web/src/app.css) · [공용 오버레이](../apps/web/src/ui/overlay.tsx)

- 녹음 하단 바는 기존 배치에서 일시정지·재개를 짧게 알려준다. 녹취 재생은 현재 발언을, 내보내기는 다운로드가 준비된 순간을 보여준다.
- Agent steps의 세로 단계, 연결선, 상태 아이콘과 완료 뒤 접힘은 작성 진행을 보여주는 패턴으로 함께 사용한다.
- 동작 줄이기를 사용하는 사람도 같은 선택·진행·완료 상태를 바로 알 수 있어야 한다. 폰과 PC에서 키보드 초점과 닫은 뒤 복귀까지 확인하고, 녹음 → 작성 진행 → 내보내기처럼 이어지는 흐름을 실행 화면에서 비교한다.
