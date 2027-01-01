# 보안 정책

## 취약점 신고

**공개 이슈, PR, 토론에 취약점 내용을 쓰지 마세요.**

취약점은 GitHub Private Vulnerability Reporting(저장소의 **Security** 탭 → **Report a vulnerability**)으로만 신고받습니다. 별도의 보안 신고 이메일 창구는 운영하지 않습니다.

신고에는 다음 내용을 담아 주세요.

- 영향받는 구성 요소와 커밋 SHA
- 재현 순서
- 예상되는 영향
- 알고 있다면 완화 방법

재현 자료는 합성 데이터로 만들어 주세요. 실제 회의 녹음, 전사문, 회의록, 사람·기관 이름, API 키, 토큰은 보내지 마세요. 본인이 운영하거나 허가받은 환경에서만 시험해 주세요.

## 지원 범위

- 지원 대상: `main` 브랜치의 최신 코드만 지원합니다.
- 응답 목표: 접수 확인 7일 이내, 초기 판단 14일 이내를 목표로 합니다.
- 공개 시점: 90일 이내를 목표로 신고자와 협의하여 정합니다.

위 일정은 법적 약속이나 보장이 아닌 운영 목표입니다.

## 설치할 때 알아 둘 점

- **팀 서버와 회의 API**: `realminute.teamserver`는 TLS를 제공하지 않으므로 리버스 프록시 뒤에서 HTTPS로만 여세요. 로그인은 두 방식입니다. `REALMINUTE_AUTH_MODE=local`은 초대 가입과 비밀번호 로그인을 쓰는 내장 계정이며, 프록시 뒤에서는 `REALMINUTE_TRUST_PROXY=1`을 지정하고 서버 포트는 프록시만 접근하게 둡니다. `local` 방식은 루프백이 아닌 `--host`를 `REALMINUTE_ALLOW_PLAIN_HTTP=1` 없이는 거절합니다. 기본값 `proxy`에서는 OpenID Connect 인증 프록시가 인증과 헤더 덮어쓰기(`X-RealMinute-Proxy-Secret` 포함)를 맡아야 합니다. 회의 API(`realminute.web`)를 직접 섞은 호스트는 인증을 직접 구현해야 합니다([docs/self-hosting.md](docs/self-hosting.md)).
- **외부 AI 서비스**: 전사·작성·검토·자막·번역·클라우드 접수를 설정하면 회의 음성이나 글이 해당 서비스로 전송됩니다.
- **개인용/로컬 서버와 Windows 앱**: 회의 자료와 녹음은 디스크에 암호화 없이 저장됩니다(`%LOCALAPPDATA%\RealMinute\Desktop\meetings` 등). OS 계정이 사용자 경계입니다. Windows 앱의 오류 로그(`logs\local-server.log`)는 비밀값·발화·경로를 가리려 하지만 완전한 익명화를 보장하지 않습니다.
- **Windows 앱의 선택 기능(기본 꺼짐)**: Gemini 전사는 음성을 Google로 보냅니다. 외부 AI 작성을 켜고 전송을 요청하면 회의 정보, 녹취록, 메모, 첨부에서 읽은 글과 조직 이름이 선택한 서비스인 Google(Gemini), Anthropic(Claude Code), OpenAI(Codex) 또는 OpenCode와 그 모델 운영 업체로 전송됩니다. 휴대폰에서 올린 녹음의 글도 포함됩니다. 자료 폴더의 문서 내용은 구독 도구로 작성할 때 허락을 받아 보냅니다. PostgreSQL 문서 발췌는 선택한 작성 AI로 보내는 데 별도로 동의한 경우에만 요청당 최대 4건, 각 500자까지 보냅니다. 로컬 AI 작성은 이 PC에서 처리하며 PostgreSQL을 참고하지 않습니다. Gemini API 키와 데이터베이스 접속 정보(비밀번호 포함)는 Windows 자격 증명 관리자에 보관하며 제거 프로그램이 지웁니다. 루프백이 아닌 데이터베이스는 인증서를 검증하는 TLS(`verify-full`)로만 연결하고, 관리·쓰기·생성·소유 권한이 있거나 다른 역할의 구성원인 계정은 거절합니다.
- **휴대폰 연결(Windows 개인용)**: 기본값은 꺼짐입니다. 켜면 같은 사설 네트워크에서 로컬 HTTPS 리스너가 열리며 QR 코드로 연결한 기기만 단일 녹음(최대 90MB)이나 조각 단위 `audio/wav` 녹음(요청당 최대 1MB·30개 조각)을 보낼 수 있습니다. 공용 와이파이에서는 켜지 마세요. 외부 기기 접속(`external_access: true`)은 지원하지 않습니다.
- **Windows 앱의 다른 서버 접속**: `https://` origin(시험용 루프백 `http://` 예외)과 명시된 `https://` 로그인 제공자 주소만 허용합니다. 이전 설치에서 공용 PC를 켠 설정(`shared_pc_account: true`)이면 창 종료·로그아웃 시 세션과 임시 저장소를 삭제합니다.

## Reporting a vulnerability

Do not report vulnerabilities in public issues, pull requests, or discussions. Report them only through GitHub Private Vulnerability Reporting (**Security** tab → **Report a vulnerability**). There is no email reporting channel.

Only the latest code on `main` is supported. We aim to acknowledge reports within 7 days, provide an initial assessment within 14 days, and coordinate disclosure within 90 days in agreement with the reporter. These timelines are targets, not legally binding commitments.

### Deployment notes

- `realminute.teamserver` does not terminate TLS; serve it only over HTTPS through a reverse proxy. With `REALMINUTE_AUTH_MODE=local` it uses built-in invite-only accounts (behind a proxy, set `REALMINUTE_TRUST_PROXY=1` and let only the proxy reach the port; a non-loopback `--host` is refused without `REALMINUTE_ALLOW_PLAIN_HTTP=1`). In the default `proxy` mode an authentication proxy must overwrite identity headers and set `X-RealMinute-Proxy-Secret`. Custom hosts built on `realminute.web` must authenticate requests themselves.
- Configured AI/cloud services receive audio or meeting text.
- Personal/local mode and the Windows desktop app store meetings unencrypted on disk; the OS account is the boundary.
- The Windows desktop app can, only after explicit opt-in, send audio to Google (Gemini transcription) and meeting text to Google (Gemini), Anthropic (Claude Code), OpenAI (Codex), or OpenCode and its GLM-5.4 model host (opencode) for AI writing. This includes text extracted from attachments. Folder excerpts require permission when using a subscription tool. Sending PostgreSQL excerpts to the selected writer requires separate consent and is limited to four excerpts of up to 500 characters each per request. Local writing runs on this PC and skips PostgreSQL. The Gemini key and the database credentials are kept in Windows Credential Manager. Non-loopback database connections use `sslmode=verify-full`, and accounts with administrative, write, create, or ownership privileges, or with role membership, are refused.
- The Windows personal-mode phone link listener is off by default, binds only to a single private IPv4 LAN interface, accepts whole uploads (up to 90 MB) or segmented `audio/wav` uploads (up to 1 MB / 30 chunks per request) from paired devices, and should not be enabled on public Wi-Fi.
