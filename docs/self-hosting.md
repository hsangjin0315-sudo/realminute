# 팀 서버 직접 설치 안내

RealMinute 팀 서버를 직접 운영하려는 사람을 위한 안내입니다. 기준은 이 저장소의 현재 소스입니다.

## 먼저 알아둘 것

팀 서버를 운영하는 방법은 두 가지입니다.

- **참조 팀 서버** `python3 -m realminute.teamserver`를 그대로 씁니다. 회의별 접근 권한, 승인, 감사 기록이 있습니다. 로그인은 내장 계정(`local`) 또는 인증 프록시(`proxy`, 기본값) 중에서 고르고, TLS는 앞단의 리버스 프록시가 맡습니다.
- 회의 API(`realminute.web`)를 섞은 HTTP 서버("호스트")를 직접 만듭니다. 위키 반영, HWPX, 사진처럼 참조 서버가 연결하지 않은 기능이 필요할 때 씁니다.

| 항목 | 저장소에 있는 것 | 운영자가 준비할 것 |
|---|---|---|
| 회의 API | `MeetingsHandlerMixin`, 참조 팀 서버 | 직접 만든다면 호스트 프로그램 |
| 회의 화면 | React 앱 소스(`apps/web`). 참조 서버는 HTML 페이지와 정적 파일을 함께 제공 | 빌드 |
| 로그인 | 참조 서버의 내장 계정(초대 가입·비밀번호), 또는 인증 프록시가 넣은 헤더 | 인증 프록시 방식이면 OpenID Connect 인증 프록시와 로그인 제공자 |
| 권한·승인·감사 | 서버 API와 웹 화면 | 관리자·승인자 그룹 지정 |
| TLS | 없음 | 리버스 프록시 |
| 상시 실행 | 서비스 파일 없음 | systemd 등 |
| 백업·업그레이드 | 전용 도구와 릴리스 없음 | 아래 수동 절차 |
| 컨테이너 | Dockerfile, Compose 파일 없음 | |

처음이라면 [내장 계정으로 실행](#내장-계정으로-실행)이 준비할 것이 가장 적습니다. 개인 PC에서 혼자 쓰는 방법은 [docs/local-server.md](local-server.md)를 보세요.

### 검증 상태 표시

- **확인**: macOS, Python 3.13에서 실행해 확인한 항목입니다.
- **미검증**: 코드와 저장소 문서를 읽고 적었으며 실행해 보지 않은 항목입니다.

**표시가 없는 명령과 설정은 모두 미검증입니다.** Linux에서는 아직 실행해 확인하지 않았습니다.

### 외부로 나가는 자료

- 전사: 회의 음성이 Google Gemini API로 전송됩니다. 기본 팀 서버는 녹음 중에도 미리 전사합니다. 긴 회의에서는 「마치기」를 누르기 전에 녹음이 끝난 구간의 음성이 Gemini로 전송될 수 있습니다.
- 작성·검토: 전사문, 메모, 첨부와 검색한 참고 자료가 선택한 AI 도구(opencode, Codex, Claude)의 모델 제공자로 전송됩니다.
- 선택 기능: 자막(Google 음성 인식), 자막 번역(DeepL 또는 Gemini), 클라우드 접수(Cloudflare R2)를 켜면 해당 서비스로도 전송됩니다.

전사 API와 작성·검토 도구는 별도로 준비합니다. 구독료나 사용량에 따른 요금이 발생할 수 있습니다. 녹음 전에 참석자 동의와 조직의 자료 반출 기준, 각 제공자의 약관과 사용 한도를 확인하세요.

## 4가지 대표 접속 케이스

이 문서는 **4번 케이스(보유 도메인 + 역프록시 + 팀 서버)**의 설치와 운영을 다룹니다. 첫 세 케이스는 [docs/local-server.md](local-server.md)에서 단계별로 따라 할 수 있습니다. 브라우저 마이크 녹음은 HTTPS 또는 `localhost`에서만 동작하므로, 사설 IP와 포트로 HTTP를 직접 열면 휴대폰에서 녹음할 수 없습니다([이유와 대안](#사설-ip와-http-직접-접속이-막히는-이유)).

| 케이스 | 세팅 | 안내 |
|---|---|---|
| 1. PC 혼자 쓰기 | Windows 설치 파일 실행, 또는 Mac·WSL 로컬 서버 | [1. PC 혼자 쓰기](#1-pc-혼자-쓰기) |
| 2. 같은 와이파이 휴대폰 QR 연결 | 첫 설정 3단계 → 「휴대폰 연결」 켜고 QR 등록 | [2. 같은 와이파이 휴대폰 QR 연결](#2-같은-와이파이-휴대폰-qr-연결) |
| 3. Tailscale 무료 개인망 외부 접속 | 관리자 계정 → HTTPS 주소 저장 → `tailscale serve` | [3. Tailscale 무료 개인망 외부 접속](#3-tailscale-무료-개인망으로-외부-접속) |
| 4. 보유 도메인 + 역프록시 팀 서버 | TLS 역프록시, 로그인 필수, 상시 실행 | [4. 보유 도메인과 역프록시 팀 서버](#4-보유-도메인과-역프록시-팀-서버) |

### 1. PC 혼자 쓰기

Windows 10·11 x64에서는 첫 공개에 함께 제공하는 설치 파일을 실행하고 **이 PC를 서버로 사용**을 고르면 전용 창과 로컬 서버가 자동으로 시작됩니다. 주소·포트·WSL이 필요 없습니다. Mac·WSL에서는 저장소를 받아 `whisper-cli`로 전사까지 실행합니다. [PC 혼자 쓰기](local-server.md#1-pc-혼자-쓰기)와 [받고 실행하기](local-server.md#받고-실행하기)를 보세요. 첫 공개의 정식 지원은 서버·웹과 Windows 설치 파일이며, Mac·WSL 직접 빌드와 macOS·iOS·Android 앱 소스는 실험적 지원입니다([플랫폼 현황](local-server.md#4대-플랫폼-현황과-실기-확인-범위)).

### 2. 같은 와이파이 휴대폰 QR 연결

Windows 개인용 앱의 「첫 설정」 3단계를 마친 뒤 「휴대폰 연결」에서 **켜고 QR 코드 보기**를 누르고, 같은 네트워크의 휴대폰으로 QR을 찍습니다. QR로 등록된 휴대폰은 자체 서명 HTTPS 인증서 핀닝으로 PC에 연결되어 모바일 웹 회의 화면을 엽니다. 공용 와이파이에서는 켜지 마세요. [같은 와이파이 휴대폰 QR 연결](local-server.md#2-같은-와이파이-휴대폰-qr-연결)과 [휴대폰 연결 (Windows 개인용)](local-server.md#휴대폰-연결-windows-개인용)을 보세요.

### 3. Tailscale 무료 개인망으로 외부 접속

PC와 휴대폰에 Tailscale을 설치하고 같은 계정으로 로그인한 뒤, 앱의 「다른 기기 접속」에서 관리자 계정을 만들고 HTTPS 주소(예: `https://my-pc.tailnet-example.ts.net`, 가상 예시)를 저장합니다. 포트 개방이나 자체 도메인 없이 `tailscale serve --bg http://127.0.0.1:18877`로 HTTPS를 엽니다. [Tailscale 무료 개인망으로 외부 접속](local-server.md#3-tailscale-무료-개인망으로-외부-접속)을 보세요.

### 4. 보유 도메인과 역프록시 팀 서버

자기 도메인으로 팀이 함께 쓰려면 아래 순서로 세팅합니다.

1. [1. 설치](#1-설치)와 [화면 빌드](#화면-빌드-미검증)를 마치고 [3. 환경 변수](#3-환경-변수)에 전사 API 키와 자료 폴더를 적습니다.
2. [로그인 필수 운영](#로그인-필수-운영)에 따라 `local`(내장 계정) 또는 `proxy`(인증 프록시)를 켜고 첫 관리자를 만든 뒤 사용자를 초대합니다.
3. [4. TLS](#4-tls)의 Caddy 또는 Nginx 예시로 도메인의 HTTPS를 종료하고, WebSocket과 큰 녹음 업로드를 서버로 넘깁니다.
4. [5. 상시 실행](#5-상시-실행)의 systemd 예시(또는 Windows 개인용 앱의 [자동 시작](local-server.md#상시-실행))로 상시 실행합니다.
5. [8. 설치 확인](#8-설치-확인)과 [첫 회의 녹음부터 저장까지](#첫-회의-녹음부터-저장까지)로 로그인, 녹음, 전사, 작성, 재시작 후 복구를 확인합니다.

### 로그인 필수 운영

팀 서버는 **항상 로그인을 켠 상태로** 운영합니다. `--no-login`은 [설치 없이 코드가 뜨는지 보기](#설치-없이-코드가-뜨는지-보기-확인)처럼 로그인 없이 화면이 뜨는지만 확인하는 시험에만 쓰고, 실제 회의 자료가 드는 서버에는 쓰지 마세요. 회의 API와 웹소켓(`/api/meetings/ws`)은 모두 인증을 요구하며, `/healthz`만 로그인 없이 `{"ok": true}`를 돌려줍니다.

- `REALMINUTE_AUTH_MODE=local`이면 [내장 계정으로 실행](#내장-계정으로-실행)의 `--init-admin`으로 첫 관리자를 만들고, 관리자 계정 메뉴의 **초대 링크 만들기**로 사용자를 추가합니다. 프록시 뒤에서는 `REALMINUTE_TRUST_PROXY=1`이 필수이고 서버 포트는 프록시만 접근해야 합니다.
- `REALMINUTE_AUTH_MODE=proxy`(기본값)이면 OpenID Connect 인증 프록시가 로그인과 [헤더 덮어쓰기](#인증-프록시가-보낼-헤더)를 맡습니다.
- 직접 만든 호스트는 [모든 요청을 인증](#호스트-프로그램-직접-만들기)해야 합니다. `MeetingsHandlerMixin`은 인증하지 않습니다.

## 1. 설치

### 필요한 것

| 항목 | 용도 |
|---|---|
| Linux 서버(권장) | 잠금에 `fcntl`을 쓰고, 일부 자식 프로세스 정리는 Linux에서만 동작합니다. Windows에서 서버를 돌리는 것은 확인하지 않았습니다. |
| Python 3.11 이상 | 서버. 기본 설치에는 외부 Python 패키지가 필요 없습니다. |
| Node.js 22.12.0 이상 권장, npm, Bash | 화면 빌드 |
| `ffmpeg`, `ffprobe` | 음성 변환과 판독 |
| Gemini API 키 | 전사 |
| `opencode` CLI | 기본 작성 실행기. [공식 안내](https://v2.opencode.ai)대로 `npm install -g @opencode/cli`로 설치합니다. 버전 번호는 확인하지 않습니다. 작성 전에 녹음 원본·링크 첨부 읽기가 실제로 막히는지 확인하고, 확인하지 못하면 작성하지 않습니다. 로그인이나 모델 설정은 해당 도구에서 합니다. |
| `codex` CLI | 기본 검토 실행기. 로그인은 해당 도구에서 합니다. |
| `claude` CLI | Claude로 작성하거나 검토할 때만 |

### 받기와 서버 설치 (미검증)

Git으로 받으려면 첫 두 줄을 함께 실행한 뒤 접근 권한이 있는 저장소 주소를 입력하세요. 예시의 서비스 계정 `realminute`과 `/srv/realminute`을 먼저 준비하세요. 설치 계정에는 소스와 가상 환경을 만들 권한이, 서비스 계정에는 소스·가상 환경을 읽고 실행할 권한과 `data/`, `home/`에 쓸 권한이 필요합니다. 소스가 이미 `/srv/realminute/app`에 있으면 `cd`부터 시작하세요. 선택 기능 설치 줄은 필요한 것만 실행합니다.

```bash
printf "Repository URL: " && read -r repo_url &&
git clone "$repo_url" /srv/realminute/app
cd /srv/realminute/app
python3 -m venv /srv/realminute/venv
/srv/realminute/venv/bin/pip install ./server
# 선택 기능
/srv/realminute/venv/bin/pip install './server[captions-google]'   # Google 자막
/srv/realminute/venv/bin/pip install './server[connector-mcp]'     # 작성 시 MCP 검색
/srv/realminute/venv/bin/pip install './server[hwpx]'              # HWPX에 사진 넣기
/srv/realminute/venv/bin/pip install ./connect                     # Markdown 지식베이스 연결
```

(`phone-link` 선택 기능은 Windows 개인용 데스크톱 앱의 로컬 네트워크 QR 연결용이며 팀 서버에는 필요 없습니다.)

`/srv/realminute`는 예시입니다. **저장소를 받은 폴더는 지우지 마세요.** 작성 도구가 그 안의 `.agents/skills/meeting-minutes-pipeline/`을 읽습니다.

### 화면 빌드 (미검증)

```bash
cd /srv/realminute/app/apps/web
npm ci
npm run build      # 결과: apps/web/dist/
```

### 참조 팀 서버 실행

로그인 방식은 `REALMINUTE_AUTH_MODE`로 고릅니다.

| 값 | 로그인 | 구성 |
|---|---|---|
| `local` | 서버 내장 계정 | 브라우저 → TLS 리버스 프록시 → `realminute.teamserver` (127.0.0.1) |
| `proxy` (기본값) | OpenID Connect 인증 프록시 | 브라우저 → TLS 리버스 프록시 → 인증 프록시로 확인 → `realminute.teamserver` (127.0.0.1) |

화면을 빌드한 뒤 3절의 환경 파일에 선택한 로그인 설정을 더하세요. 5절 예시와 같은 서비스 계정, `HOME`, `PATH`, `XDG_DATA_HOME`에서 작성·검토 CLI가 실행되고 로그인되어 있어야 합니다. 내장 계정이면 첫 관리자를 만든 뒤 4절의 HTTPS 프록시와 5절의 서비스를 설정하고 로그인하세요. 기본 주소는 `127.0.0.1:8877`이며 `--host`, `--port`로 바꿉니다. 패키지를 `pip install ./server`로 설치해 실행하면 화면 빌드 위치를 스스로 찾지 못하므로 `REALMINUTE_WEB_DIR=/srv/realminute/app/apps/web/dist`를 지정합니다. `/healthz`는 로그인 없이 `{"ok": true}`를 돌려줍니다.

#### 내장 계정으로 실행

**HTTPS가 필요합니다.** 브라우저 마이크는 HTTPS(또는 `localhost`)에서만 동작하고 iPhone 앱은 `https://`만 엽니다. `127.0.0.1`에 열고 4절의 리버스 프록시에서 TLS를 종료하세요. `local` 방식은 `--host`가 루프백이 아니면 시작을 거절합니다. 프록시가 다른 컴퓨터나 컨테이너에 있어 다른 주소에 열어야 하면 `REALMINUTE_ALLOW_PLAIN_HTTP=1`을 지정하고, 방화벽이나 내부망 설정으로 프록시만 서버 포트에 접근하게 하세요. 이 설정은 통신을 암호화하지 않습니다.

3절의 환경 파일에 아래를 더합니다.

```bash
REALMINUTE_AUTH_MODE=local
MINUTES_RECORDINGS_DIR=/srv/realminute/data/realminute/recordings
REALMINUTE_TRUST_PROXY=1
REALMINUTE_WEB_DIR=/srv/realminute/app/apps/web/dist
```

`MINUTES_RECORDINGS_DIR`에는 회의와 계정(`_auth/`)이 함께 저장됩니다. `REALMINUTE_TRUST_PROXY=1`이 없으면 HTTPS 주소에서 보낸 로그인이 403이 됩니다. 이 값은 프록시의 `X-Forwarded-Proto`와 `X-Forwarded-For`를 믿으므로 서버 포트는 프록시만 접근해야 합니다. 4절의 nginx 예시에 있는 `X-Forwarded-For` 줄이 없으면 로그인 시도 제한이 사용자별 주소 대신 프록시 주소로 묶입니다. 프록시가 두 단계 이상이면 `REALMINUTE_TRUST_PROXY_HOPS`에 그 수를 지정합니다. 프록시 없이 직접 연 서버에 `REALMINUTE_TRUST_PROXY=1`을 지정하면 `X-Forwarded-For`를 꾸며 주소별 제한을 피할 수 있습니다.

**로그인 시도 제한.** 같은 주소에서 같은 이메일로 15분 안에 5번 실패하면 5초, 30초, 300초 순으로 기다려야 합니다. 로그인한 상태에서 비밀번호를 바꿀 때 현재 비밀번호를 틀려도 계정마다 같은 횟수와 시간으로 제한합니다. 로그인에 성공한 브라우저에는 90일짜리 기기 쿠키가 남고, 그 브라우저의 시도는 따로 셉니다. 그래서 주소를 같이 쓰는 다른 사람이 틀린 비밀번호를 반복해도 이미 로그인했던 브라우저는 막히지 않습니다. 비밀번호를 바꾸거나 재설정한 바로 그 브라우저에는 새 기기 쿠키를 발급합니다. 한 브라우저는 최근에 로그인한 계정 5개까지 기억하고, iPhone 앱은 로그아웃해도 이 쿠키를 남깁니다. 처음 쓰는 브라우저나 쿠키를 지운 브라우저(Windows 데스크톱 앱의 공용 PC 설정 포함), 비밀번호를 바꾼 뒤의 다른 브라우저는 주소별 제한을 그대로 받습니다.

**첫 관리자 만들기.** 서비스와 같은 계정, 같은 환경 값으로 한 번 실행합니다. 이메일, 이름, 비밀번호(12자 이상)를 차례로 묻습니다(아래 `sudo` 명령은 미검증).

```bash
sudo -u realminute sh -c 'set -a; . /etc/realminute/env; exec /srv/realminute/venv/bin/python -m realminute.teamserver --init-admin'
```

환경 파일을 `root`만 읽게 두었다면 운영 계정이 읽을 수 있도록 소유자를 맞춘 뒤 실행하세요. 그다음 서버를 시작하고 `https://<서버 주소>/login`으로 들어갑니다.

터미널 대신 브라우저에서 첫 관리자를 만들려면 `REALMINUTE_ALLOW_WEB_SETUP=1`을 지정합니다. 계정이 하나도 없을 때 서버가 시작하면서 `/setup#token=…` 경로(1시간 유효)를 계정 저장 위치의 `_auth/setup-link.txt`에 씁니다. 로그에는 파일 경로만 남습니다. 파일의 내용을 서버 주소 뒤에 붙여 여세요. 계정을 만든 뒤에는 설정을 지웁니다.

**사용자 초대.** 관리자로 로그인해 계정 메뉴의 **접근 권한 관리 → 계정·초대 → 초대 링크 만들기**를 누릅니다. 링크는 한 번만 표시되며 한 번만 쓸 수 있고 기본 72시간 뒤 만료됩니다. 받은 사람은 링크를 열어 이메일, 이름, 비밀번호(12자 이상)를 넣고 가입합니다. 초대 링크는 메일로 보내지 않으니 직접 전달하세요. 초대 없이는 가입할 수 없습니다.

**퇴사·기기 분실.** 같은 화면에서 계정을 **정지**합니다. 로그인 세션과 실시간 연결이 즉시 끊깁니다. 기기의 자료를 원격으로 지우거나 회수하는 기능은 없습니다. 기기에 남은 안 올린 녹음은 지워지지 않으므로 가능하면 정지하기 전에 먼저 올리고, 분실한 기기는 휴대폰의 잠금·찾기 기능을 사용하세요.

**비밀번호 재설정.** 관리자는 다른 사람의 비밀번호를 바꾸거나 재설정 링크를 볼 수 없습니다. 두 가지 방법이 있습니다.

- **이메일 링크.** 아래 메일 값을 지정하면 로그인 화면의 「비밀번호를 잊었나요?」에서 본인이 요청합니다. 계정에 저장된 이메일로 60분 동안 한 번 쓰는 링크를 보냅니다. 쓸 수 있는 링크가 남아 있으면 다시 요청해도 새로 보내지 않습니다.
- **서버 PC의 명령.** 메일이 없거나 메일을 받을 수 없으면 첫 관리자 만들기 명령의 `--init-admin`을 `--reset-password <이메일>`로 바꿔 실행합니다. 새 비밀번호는 본인이 입력합니다.

메일을 켜려면 서버 환경에 `REALMINUTE_SMTP_HOST`, `REALMINUTE_MAIL_FROM`, `REALMINUTE_PUBLIC_URL`을 함께 지정합니다. 하나라도 빠지면 서버가 시작하지 않습니다. 암호화(TLS)를 지원하지 않는 메일 서버에는 보내지 않습니다. 실제 메일 서버로 보내는 것은 미검증입니다. 이 판으로 올리면 관리자가 전에 만든 재설정 링크는 모두 취소됩니다.

관리자 그룹은 기본 `admin`입니다(`REALMINUTE_ADMIN_GROUPS`로 바꿈). 화면의 확정·반영 버튼은 내장 계정 모두에게 보이지만, 서버는 해당 회의를 만든 사람(미리 준비한 회의는 준비한 사람)만 허용하며, 관리자 그룹이라는 이유만으로는 다른 사람의 회의를 확정할 수 없습니다. Windows 데스크톱 앱에는 서버의 `https://` 주소만 입력하고 로그인 제공자 주소는 비워 둡니다. iPhone 앱은 직접 빌드한 경우에만 같은 방식으로 연결합니다. 공식 지원은 추후 제공하며 실제 기기에서는 미검증입니다.

macOS, Python 3.13에서 빈 임시 자료 폴더와 대체 화면 파일로 **확인**한 범위는 `--init-admin`, `X-Forwarded-Proto`를 흉내 낸 로그인, 초대 만들기, 초대 가입, `--reset-password` 실행, `REALMINUTE_TRUST_PROXY` 없이 보낸 로그인의 403입니다. 실제 TLS 프록시, Linux, 화면 조작은 확인하지 않았습니다.

#### 인증 프록시로 실행

```bash
export REALMINUTE_PROXY_SECRET="$(openssl rand -hex 32)"   # 프록시에도 같은 값을 설정
/srv/realminute/venv/bin/python -m realminute.teamserver
```

macOS, Python 3.13에서 저장소 소스(`PYTHONPATH=server/src`)와 빈 임시 자료 폴더로 **확인**한 범위는 서버 시작, `/healthz`, 헤더가 없거나 비밀값 없이 사용자 헤더만 보낸 요청의 401, 헤더를 직접 넣은 요청의 회의 목록·화면·스크립트 200, 종료입니다(`proxy` 방식). 실제 인증 프록시, TLS, Linux, 전사·작성은 확인하지 않았습니다.

##### 인증 프록시가 보낼 헤더

| 헤더 | 내용 | 이름을 바꾸는 변수 |
|---|---|---|
| `X-RealMinute-Proxy-Secret` | `REALMINUTE_PROXY_SECRET`과 같은 값 | 바꿀 수 없음 |
| `X-Auth-Request-User` | 바뀌지 않는 계정 식별자(필수) | `REALMINUTE_USER_HEADER` |
| `X-Auth-Request-Email` | 메일 주소 | `REALMINUTE_EMAIL_HEADER` |
| `X-Auth-Request-Preferred-Username` | 표시 이름(UTF-8) | `REALMINUTE_NAME_HEADER` |
| `X-Auth-Request-Groups` | 쉼표로 구분한 그룹 | `REALMINUTE_GROUPS_HEADER` |

- 프록시는 **브라우저가 보낸 같은 이름의 헤더를 모두 덮어써야 합니다.** 그룹이 없는 사용자도 그룹 헤더를 빈 값으로 덮어씁니다.
- 비밀값이나 사용자 값이 없거나 같은 헤더가 두 번 오면 401입니다. 값에 단독 CR이 있으면 400입니다.
- 서버 포트는 프록시만 접근할 수 있게 둡니다.
- 사용자 식별자는 메일 주소처럼 재사용될 수 있는 값보다 OIDC의 발급자와 `sub` 조합처럼 바뀌지 않는 값을 쓰세요. 식별자 형식을 나중에 바꾸면 기존 회의의 소유자가 맞지 않습니다.

nginx와 oauth2-proxy를 쓴다면 4절의 `location /`에 아래처럼 더합니다(미검증). `/oauth2/` 경로 설정과 로그인 제공자 설정은 oauth2-proxy 문서를 따릅니다.

```nginx
auth_request /oauth2/auth;
auth_request_set $rm_user   $upstream_http_x_auth_request_user;
auth_request_set $rm_email  $upstream_http_x_auth_request_email;
auth_request_set $rm_name   $upstream_http_x_auth_request_preferred_username;
auth_request_set $rm_groups $upstream_http_x_auth_request_groups;
proxy_set_header X-Auth-Request-User               $rm_user;
proxy_set_header X-Auth-Request-Email              $rm_email;
proxy_set_header X-Auth-Request-Preferred-Username $rm_name;
proxy_set_header X-Auth-Request-Groups             $rm_groups;
proxy_set_header X-RealMinute-Proxy-Secret         "<REALMINUTE_PROXY_SECRET 값>";
```

`location` 안에서 `proxy_set_header`를 하나라도 쓰면 바깥의 `proxy_set_header`는 상속되지 않으므로, 4절의 헤더와 같은 블록에 적으세요.

#### Windows 데스크톱 앱으로 연결하기

설치 파일은 첫 공개에 소스와 함께 제공합니다. 그 전에는 [직접 빌드](local-server.md#windows-x64-독립-앱-미리보기)해야 합니다. 사용자가 브라우저 대신 Windows 데스크톱 설치본의 **다른 서버에 접속**을 골라 접속할 때 운영자가 안내할 값입니다.

- **서버 주소**: 경로·쿼리·계정 정보 없는 `https://` origin (예: `https://minutes.example`). 시험용으로만 `http://127.0.0.1`·`http://localhost` 루프백을 허용합니다.
- **로그인 제공자 주소(`login_origins`)**: OIDC 로그인 화면이 다른 도메인에 있으면 그 `https://` origin을 쉼표로 구분해 모두 입력합니다(비우면 외부 주소로의 이동이 차단됨).
- 앱은 `/logout`, `/oauth2/sign_out`, `/cdn-cgi/access/logout` 경로를 로그아웃으로 인식합니다. 이전 설치에서 공용 PC를 켠 경우(`shared_pc_account: true`) 창 종료 시 세션과 임시 저장소를 지웁니다. 로그아웃할 때는 공용 PC가 아니어도 지우되, 계정으로 적은 보내지 못한 메모와 회의록 초안은 남깁니다.

#### 권한과 승인

- 새 회의는 만든 사람만 봅니다. 준비해 둔 회의는 준비한 사람이 관리하고, 그 회의를 녹음한 다른 사람은 편집할 수 있습니다. 관리하는 사람이 다른 계정이나 그룹에 열람(`viewer`)·편집(`editor`) 권한을 줍니다. 개인 차단(`role: "none"`)은 그룹 권한과 녹음한 사람의 자동 편집 권한보다 우선하며, 회의를 관리하는 사람은 차단되지 않습니다. 열람 권한만으로는 녹음을 들을 수 없고 듣기를 따로 허용합니다.
- 프로젝트에 속한 회의는 그 프로젝트의 구성원이 보고 고칩니다. 프로젝트에서 뺀 사람은 다른 권한이 있어도 볼 수 없습니다. 회의를 관리하던 사람이 프로젝트에서 빠지거나 계정이 정지되면 구성원이 그 회의를 관리합니다. 프로젝트는 관리자와 관리자가 지정한 사람이 계정 메뉴의 "프로젝트 관리"에서 만듭니다.
- 내장 계정을 "게스트" 역할로 초대하면 회의를 읽지 못하고 자기 녹음만 보냅니다. 그 녹음은 게스트가 고른 계정이 관리하며, 고르기 전에는 관리자가 관리합니다.
- `REALMINUTE_ADMIN_GROUPS`의 관리자는 권한을 부여하고 권한 사용 기록(감사 로그)을 읽습니다. 모든 회의 본문이 저절로 보이지는 않습니다.
- 연결한 데이터베이스·위키 폴더·MCP는 모두가 볼 수 있는 공통 자료로 다룹니다. 앱은 이 자료를 프로젝트나 사람별로 나누지 않으므로 모두가 봐도 되는 자료만 연결하세요. 위키 반영 기능이 있는 호스트에서 회의록을 위키에 반영하면 모두가 볼 수 있게 됩니다.
- `REALMINUTE_APPROVER_GROUPS`를 지정하면 확정과 위키 반영에 다른 사람의 승인이 필요합니다. 승인자는 해당 회의의 열람권이 따로 있어야 하고, 작성에 참여한 사람은 승인할 수 없습니다. 열람, 내려받기, 공유문은 막지 않습니다.
- 부여는 `/api/meetings/access`, 승인은 `/api/meetings/approval`, 감사 기록은 `/api/meetings/access/audit?month=YYYY-MM`입니다. 화면에서는 회의의 더보기 메뉴 "접근 권한"과 "필수 승인", 관리자 계정 메뉴의 "접근 권한 관리"를 씁니다(접근 제어를 켠 서버에서만 보입니다). 승인 요청 알림은 없습니다.
- 감사 기록은 자료 폴더의 `recordings/_audit/`에 쌓이며 보존 기간과 회전이 없습니다.

#### 참조 서버에 없는 것과 남는 한계

- 사진 올리기, 위키 반영, HWPX 만들기, 클라우드 접수 가져오기는 연결하지 않았습니다.
- 호스트의 사업 목록과 참석자 선택 목록은 연결하지 않았습니다. 사업 선택 목록에는 화면에서 만든 프로젝트 가운데 본인이 구성원인 것이 나옵니다.
- 「첫 설정」, 그 안의 Gemini API·Claude Code 작성, 데이터베이스 연결은 Windows 개인용 앱 전용이며 팀 서버에는 없습니다. 팀 서버에서 PostgreSQL 자료를 참고하려면 [읽기 전용 MCP 검색](../server/README.md#회의록-작성에-읽기-전용-mcp-검색-연결)을 설정합니다.
- 참조 팀 서버의 화면은 두 로그인 방식 모두 로그인한 사람 모두에게 확정·반영 버튼을 보입니다. `proxy` 방식은 HTML의 `data-admin="1"`을, `local` 방식은 내장 계정 표시를 기준으로 합니다. 서버는 해당 회의를 만든 사람(미리 준비한 회의는 준비한 사람)만 허용하며, 관리자 그룹이라는 이유만으로는 다른 사람의 회의를 확정할 수 없습니다.
- 회의별 권한을 켜면 작성 AI의 지식베이스 검색과 파일 읽기는 작성을 요청한 사람이 볼 수 있는 프로젝트와 회의로 제한됩니다. 앱이 올리지 않아 어느 프로젝트의 것인지 알 수 없는 지식베이스 문서, 단어집, 주간계획은 거르지 않습니다. 클라우드 접수 Worker에는 회의별 권한이 적용되지 않습니다.
- 위키에 올리지 않은 회의록은 같은 프로젝트의 이전 회의이고 새 회의를 볼 사람 모두가 그 회의도 볼 수 있을 때만 작성에 참고합니다(최근 3건). 비공개 회의록은 같은 사람의 비공개 회의에만 참고합니다. 참고해 쓴 회의를 공유하거나 다른 프로젝트로 옮겨 새로 볼 사람이 생기면 화면이 먼저 확인합니다. 프로젝트에 구성원을 추가할 때는 확인하지 않습니다.
- 조직도, 실시간 접속자 이름, 접속 화면 수와 편집 수는 로그인한 모두에게 보입니다.
- 작성·검토 AI의 파일 접근은 각 CLI 설정으로 제한합니다. 다만 회의별 권한을 켜지 않으면 지식 폴더는 통째로 읽히고, opencode는 등록된 모든 사업의 문서와 실행 중인 저장소 전체를, Codex는 `/tmp`와 시스템 파일을 읽을 수 있습니다. 비밀값과 녹음은 그 밖에 두세요. 범위, 제한을 다시 넓히는 설정, 시험한 환경은 [server/README.md](../server/README.md#what-the-writing-and-review-model-can-reach)를 보세요.
- 회의가 영구 삭제되면 그 회의의 권한·승인 파일도 지워집니다. 감사 기록은 남고 그 안의 회의 식별자는 해시 값으로 바뀝니다. 큰 설치의 성능은 재지 않았습니다.

### 호스트 프로그램 직접 만들기

가장 작은 예시는 `server/tests/test_web.py`의 `_Host`입니다. **인증이 없는 시험용이므로 그대로 운영하면 안 됩니다.** 호스트가 해야 하는 일은 다음과 같습니다.

1. **모든 요청을 인증합니다.** `GET`과 웹소켓(`/api/meetings/ws`)도 포함합니다. 믹스인은 인증하지 않습니다. 변경 요청의 동일 출처 검사는 CSRF 방어이며 로그인 확인이 아닙니다.
2. 요청마다 스레드를 쓰는 서버(`ThreadingHTTPServer`)에 `MeetingsHandlerMixin`을 섞습니다.
3. `do_GET`, `do_POST`, `do_DELETE`에서 `_route_meetings_get/post/delete`를 호출합니다.
4. `_write_json`, `_write`, `_write_html`을 구현합니다. 보안 헤더는 선택 메서드 `_security_headers`로 붙입니다.
5. `web.configure(...)`로 선택 부품을 등록합니다.

| 인자 | 역할 |
|---|---|
| `identity` | 요청한 사람을 `{"id": ..., "name": ..., "groups": [...]}`(`groups`는 선택)로 돌려줍니다. 없으면 녹음한 사람이 기록되지 않고, 본인 확인이 필요한 동작과 클라우드 접수를 쓸 수 없습니다. |
| `repo_root` | HWPX 렌더러와 양식을 찾는 폴더 |
| `publisher`, `auto_publish` | 지식베이스 반영. 없으면 반영 요청은 503입니다. `publisher`에 `unpublish`가 없으면 반영한 회의를 비공개로 바꿔도 위키 문서가 남습니다. |
| `markdown_render`, `security` | 회의록 HTML 변환과 정화 |
| `list_projects`, `photos`, `backend_factory`, `host_init` | [server/README.md](../server/README.md) 참고 |

회의별 권한, 승인, 감사를 쓰려면 `web.configure_access(enabled=True, admin_groups=(...), approver_groups=(...))`도 호출합니다. 호출하지 않으면 로그인한 모두가 같은 회의를 봅니다.

HWPX 내보내기를 쓰려면 `repo_root`에 이 저장소를 받은 폴더를 지정합니다. 회의 사진도 문서에 넣으려면 서버의 가상 환경에 `hwpx` 선택 기능을 설치합니다. 렌더러는 `.agents/tools/`, 양식은 `templates/hwpx/`에 있습니다. Python 패키지(`pip install`)에는 들어가지 않고 개인용 설치본 묶음에는 들어갑니다.

### 화면 페이지

호스트가 `/meetings`에서 아래 형태의 HTML을 돌려주고, `dist/`의 파일을 함께 제공합니다. 정적 파일 경로는 호스트가 정합니다.

```html
<!doctype html>
<html lang="ko">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1.0, user-scalable=no">
<link rel="stylesheet" href="/static/app/meetings-app.css">
<div id="app" data-features="app-header accounts upload-90mb photo hwpx review materials practice-run" data-user-email="user@example.com" data-logout="none"></div>
<script type="module" src="/static/app/meetings-app.js"></script>
</html>
```

- `data-user-email`에는 로그인한 사람의 값을 HTML 이스케이프해 넣습니다.
- 화면은 이 값(`data-user-id`가 있으면 그 값)으로 이 기기에 적은 노트를 계정별로 나눕니다. 계정마다 달라야 하고 바뀌지 않아야 합니다. 둘 다 없으면 누가 적었는지 알 수 없어, 전에 적어 둔 노트를 새 녹음에 자동으로 붙이지 않습니다.
- `data-features`는 공백으로 구분한 기능 목록입니다. 팀 서버용 화면은 위 예시 값을 씁니다. `app-header`는 앱의 머리글, `accounts`는 계정 화면, `upload-90mb`는 화면의 파일 상한 90MB를 뜻합니다. 목록에 `wiki`·`local-paths`가 없으면 위키·로컬 경로 기능이 숨습니다. 목록을 생략하면 내부 포털 화면으로 동작합니다.
- 목록에 `hide-hwpx-form`을 추가하면 「내 한글 양식」 메뉴만 숨깁니다. 기존 기능 목록과 기본 HWPX를 위한 `hwpx`는 유지하세요.
- 직접 만든 호스트의 팀 서버용 화면에서 `data-admin="1"`이 없으면, `publisher`를 설정해도 위키 반영과 회의록 확정 기능이 화면에 나오지 않습니다. 호스트가 관리자로 정한 사람에게만 넣으세요. 이 값은 화면 표시만 바꿉니다. 믹스인은 관리자인지 검사하지 않으므로 해당 요청의 제한은 호스트가 해야 합니다. (참조 팀 서버 `realminute.teamserver`는 서버 권한으로 제한하며, `data-admin="1"`을 `proxy` 방식에서는 모든 로그인 사용자에게, `local` 방식에서는 관리자에게만 넣습니다.)
- `data-logout="none"`이면 로그아웃 항목을 숨깁니다. 생략하거나 다른 값이면(오프라인 화면이 아닐 때) 로그아웃 항목이 보이며, `data-logout-csrf`가 있으면 `/logout`으로 POST 전송하고 없으면 `/cdn-cgi/access/logout`으로 이동합니다.
- `meetings-font-*.woff2`는 CSS와 같은 경로에서 `Content-Type: font/woff2`로 제공하고, `LICENSE-Pretendard.md`를 함께 배포합니다.
- 자막 입력을 켜면 화면이 `./caption-processor.js`를 페이지 기준 상대 경로로 요청합니다.

## 2. 계정과 로그인 연동의 전제

- 내장 계정(`REALMINUTE_AUTH_MODE=local`)은 참조 팀 서버에만 있습니다. SSO가 필요하거나 직접 만든 호스트를 쓰면 외부 로그인 제공자와 인증 프록시가 로그인을 맡습니다.
- 인증 프록시를 쓴다면 호스트는 프록시가 넣은 사용자 헤더를 `identity`로 옮깁니다. 이때 프록시가 **클라이언트가 보낸 같은 이름의 헤더를 반드시 덮어쓰고**, 호스트 포트는 프록시만 접근할 수 있게(`127.0.0.1`) 열어야 합니다.
- `id`는 사람마다 고유하고 바뀌지 않는 값을 쓰세요. 회의의 소유자 기록에 사용합니다.
- 참석자 선택 목록이 필요하면 `MINUTES_ATTENDEE_DIRECTORY`에 저장소 밖 JSON 파일의 절대경로를 지정합니다. 이것은 로그인 계정 목록이 아닙니다.

## 3. 환경 변수

비밀값은 저장소 밖의 파일에 두고 운영 계정만 읽게 하세요.

```bash
# /etc/realminute/env  (chmod 600)
GEMINI_API_KEY=<키>
MINUTES_REPO_ROOT=/srv/realminute/app
XDG_DATA_HOME=/srv/realminute/data
```

| 변수 | 기본값 | 역할 |
|---|---|---|
| `XDG_DATA_HOME` | `~/.local/share` | 자료는 이 아래 `realminute/`에 저장 |
| `MINUTES_RECORDINGS_DIR` | `<자료 폴더>/recordings` | 녹음·회의록 저장 위치 |
| `MINUTES_GLOSSARY_DIR` | `<자료 폴더>/glossary` | 용어집 |
| `MINUTES_REPO_ROOT` | 현재 폴더 | 저장소 위치 |
| `MINUTES_RUNNER` | `subprocess` | 작성 실행기. `subprocess`(opencode), `server`(상주 opencode), `claude`. `server`가 직접 띄우는 opencode에는 비밀번호를 자동으로 만들어 걸며, `OPENCODE_SERVER_PASSWORD`로 직접 지정할 수 있음(이미 떠 있는 서버에 붙을 때는 지정한 값만 사용) |
| `OPENCODE_MODEL`, `OPENCODE_REVIEW_MODEL` | 코드의 기본값 | 쓸 수 있는 모델로 지정 |
| `MINUTES_REVIEW_RUNNER` | `codex` | `codex`, `opus`(Claude), 빈 값(작성 실행기 재사용). 「정밀」(opus)을 고른 회의는 이 값과 관계없이 항상 Claude가 검토 |
| `MINUTES_CODEX_REVIEW_MODEL` | 코드의 기본값 | Codex 검토 모델. 설치한 codex의 기본 모델 목록(`codex debug models --bundled`)에 없는 이름이면 도구를 제한할 수 없어 검토하지 않음 |
| `MINUTES_PRETRANSCRIBE` | 켬 | `0`으로 설정하면 녹음 중 미리 전사하는 기능만 꺼집니다. 녹음을 마친 뒤 요청하는 Gemini 전사와 AI 작성·검토, 별도로 켠 실시간 자막의 외부 전송은 막지 않습니다. |
| `MINUTES_JOB_TIMEOUT_SEC` | `1800` | 작업 시간 상한(초) |
| `MINUTES_MANUAL_TRASH_PURGE` | 꺼짐 | `1`이면 휴지통 자동 삭제를 하지 않음. 기본은 30일 보관 |
| `REALMINUTE_CAPTION_PROVIDER` | 꺼짐 | `google-v1`이면 실시간 자막을 켬 |
| `REALMINUTE_CAPTION_QUOTA_PROJECT` | 없음 | 자막을 켜면 필수. Speech-to-Text API를 켜고 결제를 연결한 본인 Google Cloud 프로젝트 ID. 없으면 자막만 꺼짐 |
| `REALMINUTE_AUTH_MODE` | `proxy` | 참조 서버: `local`이면 내장 계정 |
| `REALMINUTE_DATA_DIR` | `MINUTES_RECORDINGS_DIR` | `local`: 계정 저장 위치(`_auth/`). 둘 중 하나는 필수이며 `MINUTES_RECORDINGS_DIR`만 지정하는 편이 백업하기 쉬움 |
| `REALMINUTE_TRUST_PROXY` | 꺼짐 | `local`: `1`이면 리버스 프록시의 전달 헤더를 믿음. 프록시 뒤에서 필수 |
| `REALMINUTE_TRUST_PROXY_HOPS` | `1` | `local`: 믿는 프록시 단계 수 |
| `REALMINUTE_ALLOW_WEB_SETUP` | 꺼짐 | `local`: `1`이면 계정이 없을 때 1회용 `/setup` 링크를 `_auth/setup-link.txt`에 씀(1시간 유효) |
| `REALMINUTE_SMTP_HOST` | 없음 | `local`: 재설정 링크를 보낼 메일 서버. 없으면 메일 재설정을 끔 |
| `REALMINUTE_SMTP_PORT` | `465` | `local`: 465는 TLS, 다른 포트는 STARTTLS 필수 |
| `REALMINUTE_SMTP_USER`, `REALMINUTE_SMTP_PASSWORD` | 없음 | `local`: 메일 서버가 로그인을 요구할 때 |
| `REALMINUTE_MAIL_FROM` | 없음 | `local`: 보내는 주소. 메일을 켜면 필수 |
| `REALMINUTE_PUBLIC_URL` | 없음 | `local`: 링크가 열 주소. `https://이름[:포트]`만 받음. 메일을 켜면 필수 |
| `REALMINUTE_PROXY_SECRET` | 없음 | `proxy` 방식 필수. 32자 이상 |
| `REALMINUTE_ADMIN_GROUPS` | `local`은 `admin`, `proxy`는 없음 | 참조 서버: 권한 부여와 감사 조회를 하는 그룹(쉼표 구분) |
| `REALMINUTE_APPROVER_GROUPS` | 없음 | 참조 서버: 지정하면 확정 전에 승인이 필요 |
| `REALMINUTE_LOGOUT_URL` | `/oauth2/sign_out` | `proxy` 방식: 인증 프록시의 로그아웃 주소 |
| `REALMINUTE_WEB_DIR` | 저장소의 `apps/web/dist` | 참조 서버: 빌드한 화면 위치 |
| `MINUTES_HOSTED_MODE` | 꺼짐 | `1`이면 작성 모델에 스킬 파일만 제공하고 도구 권한을 좁힙니다. 이 모드의 동작은 확인하지 않았습니다. |

자료 폴더는 서비스 계정 소유로 만듭니다(미검증): `sudo install -d -o realminute -g realminute -m 700 /srv/realminute/data`

API 키를 환경에 두면 호스트가 실행하는 작성 도구에도 전달될 수 있습니다. 서버는 전용 계정으로 실행하고 그 계정이 읽을 수 있는 파일을 최소로 두세요.

자막, 번역, MCP 검색, 지식베이스 연결 설정은 [server/README.md](../server/README.md), [connect/README.md](../connect/README.md), [실시간 자막 안내](live-captions-google-2026-11-14.md)를 참고합니다.

## 4. TLS

### 사설 IP와 HTTP 직접 접속이 막히는 이유

브라우저의 마이크 녹음(`getUserMedia`)은 **보안 컨텍스트**에서만 동작합니다. 보안 컨텍스트는 HTTPS 주소와 `localhost`·`127.0.0.1` 루프백입니다. `http://<사설-IP>:<포트>`처럼 PC의 사설 IP와 포트로 직접 연 HTTP 주소는 보안 컨텍스트가 아니므로 브라우저가 마이크를 막습니다. iPhone 앱도 `https://` 주소만 받습니다. 브라우저 경고를 끄거나 서버를 HTTP로 개방해 우회하지 마세요.

안전한 대안은 네 가지입니다.

- PC 혼자: [Windows 전용 창](local-server.md#1-pc-혼자-쓰기) 또는 `http://127.0.0.1:<포트>` 루프백만 씁니다.
- 같은 와이파이 휴대폰: [QR 연결](local-server.md#2-같은-와이파이-휴대폰-qr-연결)의 자체 서명 HTTPS 리스너와 기기 핀닝을 씁니다.
- 도메인 없이 외부 접속: [Tailscale HTTPS](local-server.md#3-tailscale-무료-개인망으로-외부-접속)를 씁니다.
- 도메인과 팀 공유: 아래 역프록시로 TLS를 종료합니다.

`REALMINUTE_ALLOW_PLAIN_HTTP=1`은 프록시가 다른 컴퓨터나 컨테이너에 있어 서버를 루프백 밖에 열어야 할 때만 씁니다. 이 값은 브라우저와의 통신을 암호화하지 않으므로, 방화벽으로 서버 포트에 프록시만 닿게 해야 합니다.

### 역프록시 설정

호스트는 `127.0.0.1`에 열고 리버스 프록시에서 TLS를 종료합니다. 프록시는 브라우저가 보낸 `Host`를 그대로 넘기고 `X-Forwarded-Proto: https`와 `X-Forwarded-For`를 붙여야 합니다. 실시간 자막과 편집 동기화에 쓰는 웹소켓(`/api/meetings/ws`)과 90MB~512MB 녹음 업로드가 끊기지 않도록 Upgrade 헤더와 요청 본문 버퍼링을 확인하세요.

Caddy 예시(미검증, 인증 설정은 포함하지 않음):

```caddyfile
minutes.example {
	reverse_proxy 127.0.0.1:8877 {
		flush_interval -1
	}
}
```

Caddy는 인증서 발급과 갱신, `X-Forwarded-Proto` 설정, 웹소켓 Upgrade 전달, 요청 본문 스트리밍을 기본으로 처리합니다. 업로드 크기 제한을 따로 두지 않으므로 서버의 512MB 상한이 그대로 적용됩니다.

nginx 예시(미검증, 인증 설정은 포함하지 않음):

```nginx
server {
    listen 443 ssl;
    server_name minutes.example;
    ssl_certificate     <인증서 파일>;
    ssl_certificate_key <개인 키 파일>;

    client_max_body_size 520m;

    location / {
        proxy_pass http://127.0.0.1:8877;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection $connection_upgrade;
        proxy_read_timeout 3600s;
        proxy_send_timeout 3600s;
        proxy_request_buffering off;
    }
}
# http 블록에 추가
map $http_upgrade $connection_upgrade { default upgrade; '' close; }
```

- `client_max_body_size 520m`로 서버의 512MB 업로드 상한보다 크게 두고, `proxy_request_buffering off`로 큰 녹음을 디스크에 다시 버퍼링하지 않습니다.
- `proxy_http_version 1.1`과 `Upgrade`·`Connection` 헤더로 웹소켓을 넘기고, `proxy_read_timeout`·`proxy_send_timeout`으로 긴 녹음과 전사 요청이 끊기지 않게 합니다.
- `Host`와 `X-Forwarded-Proto`가 브라우저 주소와 맞지 않으면 변경 요청과 웹소켓이 403이 됩니다.
- 443이 아닌 포트를 쓰면 `$host` 대신 `$http_host`를 넘기세요. 포트까지 일치해야 합니다.
- 서버의 업로드 상한은 512MB, `upload-90mb`가 있는 화면의 상한은 90MB입니다.

## 5. 상시 실행

Linux 팀 서버는 아래 systemd 예시로 상시 실행합니다. Windows 개인용 앱은 [Windows 자동 시작](local-server.md#상시-실행)을 쓰세요. Windows에서 팀 서버를 직접 실행하는 것은 확인하지 않았습니다.

아래 예시를 `/etc/systemd/system/realminute.service`에 저장하세요(미검증). 직접 만든 호스트를 쓰면 `ExecStart`를 그 프로그램으로 바꿉니다. 환경 파일에 `REALMINUTE_WEB_DIR`과 1절의 로그인 설정을 넣으세요. `REALMINUTE_PROXY_SECRET`은 `proxy` 방식에서만 필요합니다.

```ini
[Unit]
Description=RealMinute team server
After=network-online.target
Wants=network-online.target

[Service]
User=realminute
WorkingDirectory=/srv/realminute/app
EnvironmentFile=/etc/realminute/env
Environment=HOME=/srv/realminute/home
Environment=PATH=/srv/realminute/venv/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=/srv/realminute/venv/bin/python -m realminute.teamserver
UMask=0077
KillSignal=SIGINT
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now realminute
journalctl -u realminute -f
```

- `PATH`에 `ffmpeg`, `opencode`, `codex`가 있는 폴더를 넣고, 도구 로그인은 서비스 계정의 `HOME`에서 합니다.
- 한 사람의 구독 로그인(Claude, ChatGPT, OpenCode Go)을 팀 서버의 여러 사용자가 함께 쓰면 제공자 약관에 걸려 계정이 정지될 수 있습니다.
- **같은 자료 폴더를 두 서버 프로세스가 함께 쓰지 마세요.**
- 참조 서버는 시작할 때 회의 백엔드를 시작합니다. 직접 만든 호스트는 `web.configure`를 첫 요청 전에 호출합니다. 회의 백엔드는 첫 회의 API 요청 때 시작하므로, 재시작 복구와 정리 작업도 그때 시작됩니다. 시작 직후 인증된 조회를 한 번 보내 두면 됩니다.
- 재시작하면 진행 중이던 작성 작업은 "서버 재시작" 사유로 중단 처리됩니다. 재시작 전에 진행 중인 회의와 작업이 없는지 확인하세요.
- 참조 서버의 상태 확인 주소는 `/healthz`입니다.

### 클라우드 접수(선택)

참조 팀 서버에는 연결하지 않았습니다. 아래는 직접 만든 호스트에 해당합니다.

서버가 꺼져 있을 때도 녹음을 받으려면 [apps/intake/README.md](../apps/intake/README.md)의 Cloudflare Worker를 배포하고, 가져오기 명령을 별도 서비스로 상시 실행합니다(미검증).

서버와 가져오기 명령은 서로 다른 프로세스이므로 **각자의 환경에** 값을 설정합니다.

| 변수 | 서버(3절의 환경 파일) | 가져오기 서비스 |
|---|---|---|
| `MINUTES_INTAKE_URL` | 필요 | 필요 |
| `MINUTES_INTAKE_KEY_SECRET` | 필요(기기 열쇠 서명) | 불필요 |
| `MINUTES_INTAKE_PULL_TOKEN` | 불필요 | 필요 |
| `XDG_DATA_HOME` | 필요 | 서버와 같은 값(진행 기록이 `realminute/intake-pull/`에 저장됨) |

`MINUTES_INTAKE_URL`이나 `MINUTES_INTAKE_PULL_TOKEN`이 없으면 가져오기 명령은 종료 코드 2로 끝납니다.

```bash
# /etc/realminute/intake-pull.env  (chmod 600)
MINUTES_INTAKE_URL=<Worker 주소>
MINUTES_INTAKE_PULL_TOKEN=<토큰>
XDG_DATA_HOME=/srv/realminute/data
```

```ini
# /etc/systemd/system/realminute-intake-pull.service (미검증)
[Unit]
Description=RealMinute intake puller
After=realminute.service

[Service]
User=realminute
EnvironmentFile=/etc/realminute/intake-pull.env
ExecStart=/srv/realminute/venv/bin/python -m realminute.intake pull --backend http://127.0.0.1:8877 --interval 30
UMask=0077
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now realminute-intake-pull
journalctl -u realminute-intake-pull -f
```

가져오기 요청도 호스트의 인증을 통과해야 하므로 `ExecStart`에 `--header-file <경로>`(인증)와 `--owner-header`(녹음한 사람 전달)를 호스트에 맞춰 더하세요. 이 헤더는 이 명령에서 온 요청에만 믿어야 합니다.

```bash
# /etc/realminute/intake-headers  (chown realminute, chmod 600)
Name: value
```

- 한 줄에 `Name: value` 하나를 적습니다. 빈 줄과 `#`으로 시작하는 줄은 건너뜁니다. 값은 인쇄 가능한 ASCII만 받습니다.
- 파일 소유자는 서비스 계정, 권한은 600입니다. systemd가 대신 읽는 `EnvironmentFile`과 달리 서비스 계정이 직접 읽습니다. Windows에서는 권한을 검사하지 않으므로 직접 제한하세요.
- 파일은 자료 폴더와 백업 대상 밖에 둡니다. 명령은 기본 자료 폴더(`XDG_DATA_HOME/realminute`) 안의 파일만 거부하므로 `MINUTES_RECORDINGS_DIR`처럼 따로 지정한 폴더는 직접 피하세요.
- 자료 백업에 넣지 않습니다. 잃어버리면 다시 만듭니다. 한 번이라도 백업에 들어갔다면 파일을 옮기는 것으로 끝내지 말고 값을 바꿉니다.
- 파일은 시작할 때 한 번 읽습니다. 값을 바꾸면 서비스를 다시 시작하세요.
- `--header 'Name: value'`도 계속 동작하지만 명령줄의 값은 다른 사용자에게 보일 수 있으므로 비밀값에는 쓰지 마세요. 같은 이름을 두 곳에 쓰면 종료 코드 2로 끝납니다.

## 6. 백업

### 백업 화면

관리자 계정 메뉴의 「백업」에서 매일 백업 설정, 지금 백업, 빈 폴더로 복원, 지운 회의의 완전 삭제를 합니다.

- 서버에 [restic](https://restic.net)이 있어야 합니다. `PATH`에 두거나 `REALMINUTE_RESTIC`에 실행 파일 경로를 적습니다.
- 팀 서버는 녹음 폴더 이름이 `recordings`일 때만 이 화면을 켭니다. 백업 대상은 그 위 폴더 전체입니다. `MINUTES_RECORDINGS_DIR`를 다른 이름의 폴더로 지정하면 이 메뉴가 없습니다.
- 복원한 자료에서는 휴대폰 연결과 로그인 세션, 쓰지 않은 초대·재설정 링크가 모두 끊깁니다. 아래 `tar` 복사본을 푼 경우에는 끊기지 않습니다.
- 정지한 계정, 바꾼 비밀번호처럼 백업 뒤에 바꾼 계정 상태는 백업 시점으로 돌아갑니다. 복원 뒤 계정 상태를 확인하세요. 백업 이후 정지한 계정은 다시 사용 가능해집니다.

### 대상

| 대상 | 내용 |
|---|---|
| `/srv/realminute/data/realminute/` (`XDG_DATA_HOME` 아래) | 녹음, 회의록 판본, 내장 계정(`recordings/_auth/`, 1절의 값을 쓴 경우), 작업 기록(`_jobs`), 휴지통(`_trash`), 용어집, 가져오기 진행 기록 |
| `MINUTES_RECORDINGS_DIR`, `MINUTES_GLOSSARY_DIR` | 따로 지정한 경우 |
| `/srv/realminute/home/.local/state/realminute/` (서비스 계정의 `HOME` 아래) | 자막 사용량 장부(자막 기능을 쓴 경우) |
| 호스트 프로그램(직접 만든 경우), 환경 파일, 서비스·프록시 설정 | 비밀값이 있으므로 암호화해 보관 |
| 저장소 밖 파일 | 참석자 목록, 지식베이스 등 |

휴지통과 화면의 예비 녹음은 백업이 아닙니다. 클라우드 접수를 쓰면 서버가 가져간 뒤에도 R2에 음성 조각이 남습니다. 회의록은 포함되지 않습니다. 조각은 휴지통 보관 30일이 지나 서버가 회의를 영구 삭제한 뒤, 가져오기 서비스가 실행될 때 지워집니다. `MINUTES_MANUAL_TRASH_PURGE=1`이면 자동 영구 삭제가 없고 저장소에는 직접 영구 삭제하는 기능도 없어 조각이 남습니다.

### 절차

서버(와 가져오기 서비스)를 멈춘 뒤 복사합니다. 실행 중 복사는 일관성을 보장하지 않습니다.

`XDG_DATA_HOME`은 서비스의 환경 파일에만 있고 운영자 셸에는 없으므로, 아래 명령은 `/srv/realminute/data`를 직접 적습니다. 다른 경로를 쓴다면 바꾸세요. 자료는 서비스 계정 소유이므로 `sudo`로 실행합니다. `sudo`를 붙인 아래 명령은 실행해 확인하지 않았습니다. `tar` 옵션은 빈 임시 자료 폴더에서 `sudo` 없이 확인했습니다.

```bash
sudo systemctl stop realminute-intake-pull realminute    # 클라우드 접수를 안 쓰면 realminute만
sudo sh -c 'umask 077; tar -C /srv/realminute/data -czf <백업 파일> realminute'
sudo systemctl start realminute realminute-intake-pull   # 클라우드 접수를 안 쓰면 realminute만
```

백업 파일은 `root`만 읽을 수 있게 만들어집니다. 복원은 서버를 멈춘 상태에서 빈 위치에 풉니다. 기존 `realminute` 폴더가 있으면 먼저 다른 이름으로 옮기세요. 푼 뒤에는 서비스 계정이 읽고 쓸 수 있도록 소유자를 맞춥니다.

```bash
sudo tar -C /srv/realminute/data -xzf <백업 파일>
sudo chown -R realminute:realminute /srv/realminute/data/realminute
```

`~/.local/state/realminute/`처럼 따로 둔 대상을 복원할 때도 소유자를 서비스 계정으로 맞춥니다.

작업 기록에 절대경로가 있으므로 **원래와 같은 경로에 복원하세요.** 실제 회의가 든 자료의 복원은 확인하지 않았습니다. 운영 전에 시험용 회의를 만들어 복원 뒤 재생과 회의록 열기가 되는지 직접 확인하세요.

## 7. 업그레이드

릴리스 태그, 배포 패키지, 자료 형식 이전 도구는 아직 없습니다. `main`의 커밋 단위로 올립니다.

```bash
cd /srv/realminute/app
git rev-parse HEAD                 # 되돌릴 커밋을 기록
git fetch origin
git diff HEAD origin/main -- server/CHANGELOG.md server/README.md apps/web/README.md
# 진행 중인 작업이 없을 때: 서버 중지 → 6절의 백업
git merge --ff-only origin/main
/srv/realminute/venv/bin/pip install ./server      # 선택 기능도 다시 설치
(cd apps/web && npm ci && npm run build)
# 서버 시작
```

- `server/CHANGELOG.md`에서 호스트 계약 변경을 확인하고 호스트를 맞춥니다.
- 자막을 이미 켠 설치는 올리기 전에 `REALMINUTE_CAPTION_QUOTA_PROJECT`를 환경 파일에 추가합니다. 값은 Speech-to-Text API를 켜고 결제를 연결한 본인 Google Cloud 프로젝트의 ID이며 Google Cloud 콘솔에서 확인합니다. 나머지 설정은 [실시간 자막 안내](live-captions-google-2026-11-14.md)를 따릅니다.
- 서버와 화면은 같은 커밋으로 올립니다. `dist/SOURCE_HASH`로 빌드가 소스와 맞는지 구별할 수 있습니다.
- 되돌릴 때는 기록한 커밋을 체크아웃해 다시 설치·빌드합니다. **새 버전이 저장한 자료를 이전 버전이 읽는다는 보장은 없으므로** 필요하면 업그레이드 전 백업도 복원합니다. 그 뒤에 만든 회의는 따로 보존해 두세요.

## 8. 설치 확인

### 설치 없이 코드가 뜨는지 보기 (확인)

저장소 루트에서 실행합니다. 화면을 먼저 빌드해야 합니다(`(cd apps/web && npm ci && npm run build)`). 로그인 없이 빈 임시 자료 폴더를 쓰고 이 PC에서만 접근합니다. 팀 서버 검증은 아닙니다.

```bash
export PYTHONPATH="$PWD/server/src" XDG_DATA_HOME="$(mktemp -d)" MINUTES_PRETRANSCRIBE=0
REALMINUTE_DEVELOPER=1 python3 -m realminute.teamserver --no-login --data "$XDG_DATA_HOME/meetings" --port 8899
# 다른 터미널에서
curl http://127.0.0.1:8899/healthz
```

첫 응답까지 10초 넘게 걸릴 수 있습니다. `Ctrl+C`로 끝냅니다. 8899 포트를 이미 쓰고 있으면 다른 번호를 지정하세요. 확인할 때는 빈 포트를 사용했습니다.

### 첫 회의 녹음부터 저장까지

팀 서버에서는 HTTPS 주소로 로그인하세요. 처음에는 실제 업무 자료 대신 가상의 회의 내용으로 진행하세요.

**녹음 시작 전**에 [서버 설정](#3-환경-변수)에서 전사·작성·검토와 자막의 전송 대상을 확인하고 해당 계정의 요금과 사용 한도를 확인하세요. 설정을 볼 수 없다면 서버 관리자에게 문의하세요. 기본 설정에서는 긴 녹음의 일부가 녹음 중에 이미 Gemini로 전송될 수 있습니다. `MINUTES_PRETRANSCRIBE=0`은 녹음 중 미리 전사하는 기능만 끄므로 종료 후 전사·작성 요청은 여전히 외부로 전송됩니다.

1. 「새 회의」에서 제목과 대화 언어를 정하고 「녹음 시작」을 누르세요. 마이크를 허용한 뒤 결정 사항과 담당자, 기한을 포함해 20초 이상 말하세요.
2. 「마치기」를 누르고 「마치고 회의록 만들기」를 선택하세요. 확인 버튼의 「외부 전송」은 외부로 보내는지 여부만 알립니다. 업체명과 요금은 표시하지 않습니다. 녹음 파일이 있다면 녹음 대신 「녹음 파일 선택」에서 파일을 고르고 「회의록 만들기」를 누르세요.
3. 전사가 끝나면 녹취를 확인하세요. 작성 중 질문이나 확인 요청이 나오면 답하고 검토가 끝날 때까지 기다리세요. 초안과 검토 판본의 결정 사항, 이름, 날짜를 녹취와 대조하세요.
4. 회의록 위의 연필 모양 「편집」을 눌러 본문을 고치고 「저장」을 누르세요. 형식 오류가 표시되면 먼저 수정하세요. 회의 목록에서 같은 회의를 다시 열어 새 판본을 확인하세요.
5. 별도 파일이 필요하면 「내보내기」에서 「회의록 (Markdown)」을 받으세요. 녹취만 있는 회의에서는 「녹취 (TXT)」와 「자막 (SRT)」을 받을 수 있습니다.

### 팀 서버를 만든 뒤 점검할 것 (미검증)

- [ ] (`local` 방식) 초대받지 않은 사람은 가입할 수 없고, 관리자가 아닌 계정은 초대를 만들 수 없다.
- [ ] 로그인하지 않은 요청이 회의 API와 웹소켓에서 모두 거절된다.
- [ ] 호스트 포트가 외부에서 직접 열리지 않는다.
- [ ] HTTPS 주소에서 녹음, 중지, 전사, 작성, 검토가 끝까지 된다(합성 내용으로 시험).
- [ ] 서버를 재시작한 뒤 회의와 회의록이 그대로 보인다.
- [ ] 백업을 다른 장비의 같은 경로에 복원해 열 수 있다.
