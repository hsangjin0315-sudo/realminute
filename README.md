# RealMinute

**Meeting minutes grounded in your real work.**

RealMinute turns a meeting recording into minutes with decisions and follow-ups. A recording does not say who people are, which project a decision belongs to, or what was agreed last time. The writer looks that context up in your own knowledge base.

## 한국어

**RealMinute은 실제 업무 자료에 근거해 회의록을 씁니다.**

회의를 녹음하거나 녹음 파일을 올리면 전사한 뒤 결정과 후속조치를 정리한 회의록을 씁니다. 녹음에 없는 사람의 소속, 사업, 지난 합의는 사용자의 지식베이스에서 찾습니다. 화면과 안내 문구는 한국어입니다.

처음이라면 원하는 결과에 따라 시작하세요.

- **녹취만 필요할 때**는 [Mac·WSL 로컬 서버](docs/local-server.md#받고-실행하기)에서 Whisper로 전사해 TXT나 SRT로 받습니다.
- **회의록 작성과 저장까지** 하려면 [팀 서버 설치](docs/self-hosting.md) 후 [첫 회의 녹음부터 저장까지](docs/self-hosting.md#첫-회의-녹음부터-저장까지)를 따르세요. 기본 설정에서는 긴 녹음 도중에도 일부 음성이 Gemini로 전송될 수 있습니다. 녹음 전에 [전송 대상과 비용](docs/self-hosting.md#외부로-나가는-자료)을 확인하세요.
- **외부 전송 없이 회의록을 쓰려면** [Windows 앱](docs/local-server.md#실행과-데이터-보관)에서 Whisper와 이 PC의 작성 모델을 함께 사용합니다. 첫 공개에서 Windows 설치 파일을 정식 지원합니다.

Windows 개인용 앱을 처음 열면 「첫 설정」 **3단계**(기본 설정 → AI 고르기 → 다른 기기 접속)가 안내됩니다. 이후에는 상단 계정 메뉴의 「첫 설정」과 「자료·연결 설정」에서 바꿉니다. 「자료 참고(읽기)」와 「위키 올리기(쓰기)」는 따로 연결하며, 자세한 화면 이름은 [첫 설정과 상단 설정](docs/local-server.md#첫-설정과-상단-설정)을 보세요.

## Why RealMinute / 핵심 장점과 차별점

1. **회사·프로젝트 자료 MCP 연결 참고**: 사내 위키·문서 폴더·읽기 전용 DB·MCP를 연결해 AI가 회의록 작성 시 실제 프로젝트와 조직 맥락을 참고합니다.
2. **단어장 자동 업데이트 및 반영**: 회의 중 나온 고유명사·사내 용어·인물 정보를 단어장으로 자동 갱신하고 다음 전사·회의록에 반영합니다(회사·부서·개인 계층 관리).
3. **회의록 자체가 자료로 쌓이는 환류 시스템**: 확정된 회의록이 다시 위키와 지식 자료로 축적되어 이후 회의록 작성 때 자동으로 참고되는 선순환 구조입니다.
4. **불확실한 내용은 AI가 먼저 질문하고 답변에 따라 수정**: 애매한 결정·담당·일정은 AI가 먼저 되물어보고, 사용자 답변을 반영해 회의록을 정확하게 고쳐 줍니다.
5. **원하는 양식으로 Markdown(.md)·한글(.hwpx) 출력**: 기본 오픈소스 한글 양식 3종과 사용자 지정 한글 양식을 지원해 Markdown과 HWPX 문서로 바로 출력합니다.
6. **로컬 AI·외부 AI 모두 호환 — 보안과 성능 선택**: 민감한 회의는 내 PC의 로컬 전사·로컬 AI로 외부 전송 없이 처리하고, 성능이 필요할 때는 명시적 동의 하에 외부 AI를 선택할 수 있습니다.
7. **오픈소스(Apache-2.0) — 자유로운 커스텀**: 전체 코드가 공개되어 개인·팀의 업무 흐름에 맞게 양식·연동·기능을 자유롭게 수정·확장할 수 있습니다.
8. **멀티디바이스·멀티어카운트·권한 설정으로 회사 도입 가능**: 개인 PC 원클릭 사용부터 같은 와이파이 휴대폰 QR 연결, 팀 서버 로그인·프로젝트별 열람/편집 권한·감사 로그까지 한 벌의 앱으로 확장됩니다.
9. **시스템 소리 + 마이크 동시 녹음 & 감시 폴더 자동 접수**: 화상회의 소리까지 함께 녹음하거나, 지정 폴더에 녹음 파일만 넣어 두면 자동으로 회의록 파이프라인에 접수됩니다.
10. **오프라인·끊김 복구와 원음 보존·자동 백업**: 네트워크가 끊기거나 앱을 닫아도 녹음과 메모가 유실되지 않고 재연결 시 이어 올리며, 일일 증분 백업(`restic`)과 복원을 지원합니다.
11. **녹취 문장 직접 하이라이트 & 타임스탬프 원음 이동**: 중요한 녹취 문장에 직접 하이라이트를 남기고, 회의록·전사의 시각 버튼을 누르면 해당 원음 구간으로 즉시 이동합니다.
12. **공동 검토와 판본 이력 비교·복원**: 팀원이 함께 회의록을 검토하고, 이전 수정 판본을 언제든 비교하거나 복원할 수 있습니다.

## First public release scope / 첫 공개 범위

**정식 지원 (Officially supported)**

- **서버·웹 핵심**: `server/`, `apps/web/`, `connect/`. Python 서버, 한국어 웹 화면, 녹음·전사·회의록 작성·검토·내보내기, 지식베이스 연결.
- **Windows 설치 파일**: Windows 10·11 x64 (`apps/desktop/`, `scripts/build_desktop.py`). 서명되지 않은 NSIS 설치 파일을 소스와 함께 제공합니다.

**실험적 지원 (Experimental, source included; official support planned)**

- **macOS**: 로컬 서버와 macOS 앱 빌드 소스 (`scripts/local_server.py`, `scripts/build_macos_app.py`).
- **iOS**: 아이폰 녹음 앱 소스 (`apps/ios/`). 본인 Apple 계정으로 서명·빌드해야 합니다.
- **Android**: WebView·녹음 앱 소스 (`apps/android/`). 직접 빌드해야 하며 APK 배포는 없습니다.

실험적 지원은 소스와 빌드 절차를 제공하지만 서명 배포와 실기기 검증은 끝내지 않았습니다. 정식 지원으로 올릴 때 검증 범위를 함께 넓힙니다.

## How RealMinute works

RealMinute splits work between the client surfaces, the meeting server, and the writing pipeline. The server stores sessions on your machine or server. External transcription and writing run only when you configure and consent to them.

```mermaid
flowchart LR
  subgraph Client["Client surfaces"]
    Web["Web app (React, Korean UI)"]
    Desktop["Windows desktop (Electron)"]
    Mobile["iOS / Android app (experimental source)"]
  end

  subgraph Relay["Optional services"]
    Worker["Cloud intake Worker"]
    Captions["Google Cloud Speech-to-Text and DeepL / Gemini captions"]
  end

  subgraph Server["RealMinute server (Python)"]
    API["/api/meetings/* HTTP and WebSocket"]
    Auth["Accounts, per-meeting access, audit log"]
    Rec["Recording chunks, backup and trim"]
    Store["Sessions: metadata, memo, transcript, minutes versions"]
    Transcribe["Transcription: Gemini or whisper.cpp"]
    Pipeline["Writing and review pipeline"]
    Export["Markdown / TXT / SRT / HWPX and Hangul form"]
    Publish["Wiki publish to Markdown folder"]
  end

  subgraph Context["Knowledge base (realminute_connect)"]
    Providers["Markdown folder, read-only PostgreSQL, optional MCP"]
  end

  subgraph Agents["Authoring agents"]
    Runner["opencode, Claude Code or Codex"]
  end

  Web --> API
  Desktop --> API
  Mobile --> Worker
  Worker --> API
  Web --> Captions
  Captions --> API
  API --> Auth
  API --> Rec
  API --> Store
  Rec --> Store
  Store --> Transcribe
  Transcribe --> Store
  Store --> Pipeline
  Pipeline --> Context
  Context --> Providers
  Pipeline --> Runner
  Runner --> Pipeline
  Pipeline --> Store
  Store --> Export
  Store --> Publish
  Export --> Web
  Publish --> Providers
```

The recording path keeps audio on the device until chunks reach the server and resumes interrupted uploads. The writer looks up project history, notes, and vocabulary through the configured context providers, asks about open points, and saves reviewed minutes as versions. See [docs/self-hosting.md](docs/self-hosting.md) and [server/README.md](server/README.md) for the API and job details.

## Screenshots

These screens come from an isolated local server seeded with fictional meetings, speakers, and projects. No real meeting data appears in them.

| Home and meeting list | Transcript, speaker labels and manual highlights |
| --- | --- |
| ![Meeting list](docs/assets/01-home-meetings.avif) | ![Transcript and highlights](docs/assets/02-meeting-transcript.avif) |

| Minutes writing and collaborative review | File export including a custom Hangul form |
| --- | --- |
| ![Minutes review](docs/assets/03-minutes-review.avif) | ![Hangul form export](docs/assets/04-hangul-form-export.avif) |

## Ways to use RealMinute

- **Personal / local mode.** Run a single-user local server on macOS or WSL Linux ([docs/local-server.md](docs/local-server.md)). Transcription runs locally with `whisper.cpp`; no API key or external AI CLI is required. Without AI writing you get a transcript only, not minutes.
- **Self-hosted team server.** Run `python3 -m realminute.teamserver` behind your own TLS reverse proxy, with built-in invite-only accounts or an OpenID Connect authentication proxy. It adds per-meeting access control, optional approval, and an audit log. See [docs/self-hosting.md](docs/self-hosting.md) (in Korean).
- **Windows x64 desktop app (officially supported in the first public release).** The repository includes the Electron desktop shell and unsigned NSIS installer build (`scripts/build_desktop.py`) that run the local mode or connect to an existing team server. In personal mode, choose Ollama (0.12.6 or later) or llama.cpp to write minutes with a model running on this PC. After you opt in during first-run setup, the Windows desktop app can also use Gemini for transcription and writing (your own API key) or write with a locally installed Claude Code, Codex, or opencode (OpenCode Go) signed in to your own subscription (plans other than personal paid ones get a warning about your organization's rules). Separately, after AI writing is chosen, the top menu's **자료·연결 설정 → 데이터베이스** connects a read-only PostgreSQL database and asks you to consent to sending up to four 500-character excerpts per writing request to that writing AI; first-run setup does not enable PostgreSQL excerpts. The build script pins its `whisper.cpp` and FFmpeg inputs by hash and does not ship those inputs. See [docs/local-server.md#windows-x64-독립-앱-미리보기](docs/local-server.md#windows-x64-독립-앱-미리보기).
- **Phone link (optional, Windows desktop personal mode).** An off-by-default local-network HTTPS listener lets a paired mobile client send whole microphone recordings (up to 90 MB) or segmented `audio/wav` recordings (up to 1 MB / 30 chunks per request via `/recording/start`, `/recording/chunks`, `/recording/receipts`, `/recording/stop`) over QR pairing. See [docs/local-server.md#휴대폰-연결-windows-개인용](docs/local-server.md#휴대폰-연결-windows-개인용). The companion iOS and Android apps are experimental and provided as source only; sign and build them with your own accounts ([docs/ios-build.md](docs/ios-build.md), [apps/android/README.md](apps/android/README.md), in Korean).

## First-run setup, top settings and sign-in duration

The Windows personal desktop app opens a three-step **첫 설정** on first launch. Every step can be skipped individually or with **모두 건너뛰고 시작**, and all external transfers start off.

1. **기본 설정** — storage folder (the **폴더 바꾸기** button appears only in the installed Windows app when there are no meetings, login accounts or paired phones), **사용자 이름** and **조직 이름**.
2. **AI 고르기** — transcription (**이 PC (로컬)** or **API (Gemini)**) and writing (**AI 없이**, **로컬(보안)** with Ollama 0.12.6+ or llama.cpp on `127.0.0.1`/`::1`, **API (Gemini)**, or a connected subscription tool: Claude Code, Codex or opencode). The screen states what leaves the PC before you opt in.
3. **다른 기기 접속** — optional admin account and HTTPS address for phones and other PCs.

Later changes are in the top-right **설정 메뉴 / 계정 메뉴**: **첫 설정** reopens those three steps, **자료·연결 설정** opens the **위키 폴더**, **자료 폴더** and **데이터베이스** tabs, and **녹음 설정** sits in the same menu (with **작성 AI 관리** and other items shown when permitted). Folder and PostgreSQL connections live in **자료·연결 설정**, not in first-run setup ([docs/local-server.md#첫-설정과-상단-설정](docs/local-server.md#첫-설정과-상단-설정), in Korean).

**Wiki reference and wiki upload are separate.** **자료 참고(읽기)** shows whether the source folder used for document lookup is connected and reachable, while **위키 올리기(쓰기)** shows whether a wiki folder is chosen for uploads and puts a confirmed version into `meetings` there. The settings dialog and a refused upload report the two directions separately, for example `자료 참고(읽기): 연결됨 · 위키 올리기(쓰기): 꺼짐`. Connecting a source folder is not the same as searching it: the folder is searched only when the selected writer is a subscription tool (Claude Code, Codex or opencode), and you are asked whether document excerpts may be sent when writing. PostgreSQL excerpts are a separate opt-in in **자료·연결 설정 → 데이터베이스** and are not used with local AI writing.

**Sign-in duration.** With built-in team-server accounts (`REALMINUTE_AUTH_MODE=local`), a session renews on activity for 14 days and never past 90 days from sign-in; signing out or switching accounts ends the old session. In Windows personal mode, sign-in from a phone or another PC's browser lasts 14 days by default, while the personal desktop app (non-shared PC) lasts 400 days and extends to 400 days when fully closed and reopened before expiry ([docs/local-server.md#다른-기기-접속](docs/local-server.md#다른-기기-접속), in Korean).

All quoted button and status labels are the Korean strings shown in the UI.

## Open the meeting screen

This macOS or WSL Linux quick start produces a transcript only. For generated minutes, follow the [team server guide](docs/self-hosting.md) and [record, edit and save](docs/self-hosting.md#첫-회의-녹음부터-저장까지). You need Python 3.11 or later, `ffmpeg`, `ffprobe`, `whisper-cli`, and a multilingual Whisper model ([how to get them](docs/local-server.md#준비물)). For the web build, we recommend Node.js 22.12.0 or later.

```bash
printf "Repository URL: " && read -r repo_url &&
git clone "$repo_url" realminute
cd realminute
(cd apps/web && npm ci && npm run build)
python3 -I scripts/local_server.py --data "$HOME/.realminute-local" --init owner
python3 -I scripts/local_server.py --data "$HOME/.realminute-local" --model "$HOME/models/ggml-base.bin" --port 8765
```

If you already have the source, skip the first three lines and start at the repository root. Run the `--init` command once; it asks for a password of 12 or more characters. Open `http://127.0.0.1:8765` and sign in as `owner`. For several users, set up the team server instead ([docs/self-hosting.md](docs/self-hosting.md)).

## What it does

- **Record and upload.** The web app records from a microphone or system audio, resumes interrupted chunk uploads, and accepts audio files. It warns you during recording when the microphone or shared system audio stays silent.
- **Notes and materials.** You can take timestamped memos and attach reference files and photos. Photo storage is supplied by the host (the reference team server does not enable photo uploads).
- **Transcription.** Team servers use Gemini to transcribe audio and separate speakers; long recordings are split with `ffmpeg`. The local server uses `whisper.cpp`. Windows desktop users can also opt into Gemini transcription.
- **Writing and review.** In server mode, an agent writes the minutes, asks you about open points, and runs a review pass. You can edit, request a revision, compare versions, and confirm the final version. The macOS and WSL local server produces a transcript only. In Windows personal mode, you can also choose a local model for writing or opt into a cloud writer.
- **Working together.** People on the same team server see who is online and edit minutes and memos at the same time. An optional attendee directory lists your organization's departments and people.
- **Context from your sources.** Search, project lists, and vocabulary come from providers that you register. A provider for a folder of Markdown files is included.
- **Publishing.** In custom hosts that register a publisher, you can send an eligible version back to your knowledge base, with or without confirming it. A version is eligible after a review pass or a human edit, with no open questions or structural errors and with its project settled. Confirming publishes automatically only if the host sets `auto_publish`. In Windows personal mode, **자료 참고(읽기)** and **위키 올리기(쓰기)** are configured and reported separately in **자료·연결 설정 → 위키 폴더**.
- **Live captions (optional).** Captions use Google Cloud Speech-to-Text and need your own project ID in `REALMINUTE_CAPTION_QUOTA_PROJECT` (see [server/README.md](server/README.md#live-captions)). Caption translation uses DeepL or Gemini.
- **Cloud intake (optional).** A Cloudflare Worker accepts recordings while a custom host meeting server is unreachable.

## Before you deploy

- **Team server.** `python3 -m realminute.teamserver` serves the built web app with per-meeting access, optional approval, and an audit log, behind your own TLS reverse proxy. Behind an authentication proxy it sets `data-admin="1"` on the page for all signed-in users; with built-in accounts only administrators get it. Permissions are enforced on the server. It sends no approval notifications and does not include photo uploads, wiki publishing, HWPX export, or cloud intake. To build your own host instead, mix in the `realminute.web` HTTP handler. See [docs/self-hosting.md](docs/self-hosting.md) (in Korean).
- **Team sign-in.** `REALMINUTE_AUTH_MODE=local` turns on built-in accounts (invite-only signup and password login). The default, `proxy`, relies on your authentication proxy. The server does not terminate TLS or provide SSO itself; serve it over HTTPS. With `local`, it refuses a non-loopback `--host` unless `REALMINUTE_ALLOW_PLAIN_HTTP=1`, and signed-in sessions renew for 14 days on activity up to a 90-day maximum from sign-in.
- **Your data leaves your machine in server mode.** Check the configured providers, API charges and subscription limits before you start recording. By default, the team server may send parts of a long recording to Google Gemini while you record. `MINUTES_PRETRANSCRIBE=0` disables only this early transcription. Audio still goes to Google when you request transcription after recording. Transcripts, memos, attachments, and retrieved context go to the model provider that writes and reviews the minutes. Publishing, captions, and cloud intake send data to the services you configure. In personal/local mode, audio and transcripts stay on your machine by default, unencrypted on disk. The Windows desktop app has external options that are off until you turn them on. Gemini transcription sends the audio to Google. Local writing uses a loopback address (`127.0.0.1` or `::1`) and skips PostgreSQL. For both steps to run locally, choose Whisper for transcription and use a model hosted on this PC. Cloud writing sends the meeting title, date, time, type, place, attendees and agenda, the transcript, memos, text read from attachments, and the organization name to Google (your Gemini API key), Anthropic (Claude Code), OpenAI (Codex), or OpenCode and its GLM-5.4 model host (opencode), including text from recordings uploaded from a paired phone. In Windows personal mode, the app includes PostgreSQL excerpts in a cloud writing request only if you consent to sending them to the selected provider. Each request can include up to 4 excerpts of up to 500 characters each. If you configure live captions through environment variables, audio goes to Google, and caption translation sends text to DeepL or Gemini. The app warns that Google may use content sent with a free Gemini API key to improve its products and that people may read it, so do not use a free key for confidential meetings.

## Platform status and verification scope

The UI strings and guidance are Korean throughout. This table states what the repository actually ships and what has been verified; it does not claim device testing that has not happened. See [First public release scope](#first-public-release-scope--첫-공개-범위) for the official and experimental support split.

| Platform | In this repository | Verified | Not verified |
|---|---|---|---|
| **Windows 10·11 x64** (officially supported) | Electron desktop shell (`apps/desktop/`) and unsigned NSIS installer build (`scripts/build_desktop.py`) | `windows desktop` CI runs the `apps/desktop` Node tests; a manual post-install check procedure is documented in [docs/local-server.md#설치-후-windows-검증](docs/local-server.md#설치-후-windows-검증) | Signed installer, `windows-installer.yml`, real Tailscale, and physical phone pairing |
| **macOS** (experimental) | Local and team server source; macOS app build script (`scripts/build_macos_app.py`); Xcode build host for iOS | Items marked **확인** in [docs/self-hosting.md](docs/self-hosting.md) (macOS, Python 3.13), unsigned iOS build with Xcode 27.3 ([docs/ios-build.md](docs/ios-build.md)), Mac Chromium screen checks | Production deployment and real TLS proxy; Linux server operation is also unverified |
| **iOS** (experimental) | iPhone recording app source (`apps/ios/`, Swift) only; no signed build or App Store package | `ios unsigned build` CI (`xcodebuild` with `CODE_SIGNING_ALLOWED=NO`) and the unsigned build command in [docs/ios-build.md#서명-없이-빌드만-확인하기](docs/ios-build.md#서명-없이-빌드만-확인하기) | Installing and recording on a physical iPhone, iOS Safari behavior, and App Store distribution |
| **Android** (experimental) | WebView and microphone recording app source (`apps/android/`); no APK package | Python translations of the Kotlin contracts (`apps/android/tests/`); emulated mobile viewports in Chromium browser tests | APK compilation, permissions and notifications on a physical Android device |

WSL Linux can run the local transcription server via `scripts/local_server.py`; the Linux team server has not been verified (see the verification markers in [docs/self-hosting.md](docs/self-hosting.md)).

## Requirements

For the **team server**:

- Python 3.11 or later
- `ffmpeg` and `ffprobe` on `PATH`
- Node.js to build the web app (22.12.0 or later recommended)
- A `GEMINI_API_KEY` for transcription
- A writing agent CLI. The default writer is `opencode`. The default reviewer is `codex`.
- Optional Python extras (see [server/README.md](server/README.md)):
  - `pip install "./server[hwpx]"` — photos in HWPX export
  - `pip install "./server[captions-google]"` — Google Cloud Speech-to-Text live captions
  - `pip install "./server[connector-mcp]"` — read-only MCP search during writing
  - `pip install "./server[phone-link]"` — `cryptography` for the Windows local-network QR phone listener

For **personal/local mode** (macOS / WSL Linux), see [docs/local-server.md](docs/local-server.md) (`whisper-cli` + multilingual Whisper model; no `GEMINI_API_KEY` or agent CLI needed). For **Windows x64 desktop**, the installer includes the transcription model. Local writing requires a separate model and Ollama or llama.cpp.

## Writing agents

The writing agent reads its instructions from `.agents/skills/meeting-minutes-pipeline/` in the repository root. Run the server from there, or set `MINUTES_REPO_ROOT` to it.

To choose other agents, set these variables:

| Variable | Values |
|---|---|
| `MINUTES_RUNNER` | `subprocess` (default, `opencode run`), `server` (`opencode serve`), or `claude` |
| `MINUTES_REVIEW_RUNNER` | `codex` (default), `opus` (Claude), or empty to reuse the writer. Meetings where `정밀` (opus) is picked are always reviewed by Claude |
| `OPENCODE_MODEL`, `MINUTES_CODEX_REVIEW_MODEL`, `MINUTES_OPUS_MODEL` | Model names |

## Connect your knowledge base

The Markdown provider needs both the server and the connector. From the repository root on macOS or Linux (including WSL), use Python 3.11 or later with `venv` and pip. Create a virtual environment as shown, or activate your existing team server environment and skip the first two commands. Run the example and the team server in that same environment and shell. The example reads the fictional company in `demo/`.

```bash
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install ./server ./connect
export MINUTES_SEARCH_PROVIDER=markdown
export MINUTES_PROJECT_REGISTRY=markdown
export MINUTES_MARKDOWN_ROOT="$PWD/demo/brain"
python3 -m realminute.context project list
```

For other sources, write an adapter and check it with the conformance tests. [`connect/README.md`](connect/README.md) has the walkthrough (in Korean), and [`connect/SPEC.md`](connect/SPEC.md) has the specification. The package includes a Markdown folder adapter and a read-only PostgreSQL adapter.

## Repository layout

| Folder | Content | Guide |
|---|---|---|
| `apps/web/` | Meeting screen (React) and optional native recording bridge (`src/lib/native-bridge.ts`) | [`apps/web/README.md`](apps/web/README.md) |
| `apps/desktop/` | Windows Electron desktop shell and NSIS installer | [`docs/local-server.md`](docs/local-server.md) |
| `apps/ios/` | iPhone recording app (Swift, source only) | [`docs/ios-build.md`](docs/ios-build.md) |
| `apps/android/` | Android WebView and recording app (Kotlin, source only) | [`apps/android/README.md`](apps/android/README.md) |
| `apps/intake/` | Cloud intake Worker | [`apps/intake/README.md`](apps/intake/README.md) |
| `server/` | Meeting API, recording service, team server, transcription, writing and review jobs | [`server/README.md`](server/README.md) |
| `connect/` | Context exchange spec, MCP server, adapters, conformance tests | [`connect/README.md`](connect/README.md) |
| `demo/` | Fictional knowledge base for trials and tests | [`demo/README.md`](demo/README.md) |
| `docs/` | Korean UI and setup guides, design principles, and build/verification notes | [`docs/local-server.md`](docs/local-server.md), [`docs/ios-build.md`](docs/ios-build.md), [`docs/design-principles.md`](docs/design-principles.md) |

## Contributing

Read [CONTRIBUTING.md](CONTRIBUTING.md) for how to submit changes, DCO sign-off, data rules, and tests. For vulnerability reports, follow [SECURITY.md](SECURITY.md).

## License

Apache License 2.0. See [LICENSE](LICENSE). The web app bundles the Pretendard font under its own [license](apps/web/LICENSE-Pretendard.md).
