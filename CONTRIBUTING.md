# RealMinute 기여 안내

RealMinute는 회의 녹음으로 회의록을 만들고 양식에 옮기는 시간을 줄이는 오픈소스 프로젝트입니다.

## 제안과 제출

| 종류 | 방법 |
|---|---|
| 문서 개선, 번역, 오류 수정 | PR을 바로 보내도 됩니다. |
| 새 기능 | 구현하기 전에 [기능 제안 이슈](../../issues/new?template=feature_request.yml)를 열고, 유지관리자와 목적과 범위를 합의한 뒤 코드를 보냅니다. |
| 보안 취약점 | 이슈나 PR에 쓰지 말고 [SECURITY.md](SECURITY.md)를 따릅니다. |

모든 기여는 검토를 거쳐 반영 여부를 정합니다. 병합은 유지관리자가 합니다.

## 기여 동의 방식

외부 기여자는 [Developer Certificate of Origin(DCO) 1.1](https://developercertificate.org/)에 동의합니다. 별도의 기여자 계약(CLA)은 받지 않습니다. DCO는 이 기여를 직접 작성했거나 이 저장소의 라이선스로 제출할 권리가 있음을 확인하는 선언입니다. 또한 이 프로젝트와 기여가 공개되며, 기여와 함께 제출한 모든 개인 정보(`Signed-off-by` 포함)를 포함한 기여 기록이 무기한 보관되고 이 프로젝트나 관련 오픈소스 라이선스에 따라 재배포될 수 있음을 이해하고 동의하는 선언입니다.

동의는 커밋마다 `-s` 옵션으로 표시합니다.

```bash
git commit -s
```

커밋 메시지 끝에 아래 줄이 붙습니다. 이름과 메일 주소는 committer 신원(`GIT_COMMITTER_NAME`·`GIT_COMMITTER_EMAIL`, 없으면 `git config`의 `user.name`·`user.email`)에서 가져옵니다. `pre-push` 훅이 `Signed-off-by`를 포함한 커밋 메시지에서 noreply와 예시 도메인(`example.com`, `*.example` 등) 밖의 메일 주소를 막으므로, 커밋 작성자·committer·`Signed-off-by`에 모두 GitHub noreply 주소를 사용해야 합니다.

```text
Signed-off-by: 이름 <id+username@users.noreply.github.com>
```

로컬 저장소에 메일 주소를 다음처럼 설정합니다(`GIT_COMMITTER_EMAIL`을 따로 지정한다면 같은 noreply 주소를 씁니다).

```bash
git config user.email '<id+username@users.noreply.github.com>'
```

이미 만든 마지막 커밋에는 `git commit --amend -s`로 붙입니다.

## 데이터 규칙

실제 회의 자료와 이름은 저장소, 이슈, PR, 댓글 어디에도 넣지 않습니다.

- `demo/`의 가상 회사와 `example.com` 또는 `*.example` 주소 같은 합성 데이터만 씁니다.
- 실제 녹음, 전사문, 회의록, 메일, 문서, 양식, 사람·기관 이름을 커밋하지 않습니다.
- 미디어와 오피스 파일은 `demo/`, `templates/`, `fixtures/synthetic/`에만 두며 합성 자료여야 합니다.
- 데이터 파일은 `data-manifest.txt`에 고정되어 있습니다. 목록에 없는 데이터 파일을 더하거나 바꾸는 커밋은 막힙니다. 새 더미 데이터는 별도 PR로 보내 주세요. 목록은 유지관리자가 갱신합니다.
- 화면 캡처는 데모 자료 화면만 PR에 첨부하고 커밋하지 않습니다.

## 준비

Git, Bash(4 이상), Python 3.11 이상, Node 22 이상이 필요합니다. 녹음·전사 경로는 `ffmpeg`와 `ffprobe`를 사용합니다. Windows에서는 WSL 같은 POSIX 셸을 씁니다. macOS 기본 Bash는 3.2이므로 유출 방지 훅을 돌리려면 Bash 4 이상을 따로 설치하세요.

클론한 뒤 한 번, 유출 방지 훅을 켭니다.

```bash
git config core.hooksPath .githooks
```

훅은 커밋과 push 내용에서 비밀값, 실제처럼 보이는 메일 주소, 허용 폴더 밖의 미디어·오피스 파일, 5 MB를 넘는 파일 등을 막습니다. `pre-push` 훅은 `Signed-off-by`를 포함한 커밋 메시지도 검사해 noreply와 예시 도메인 밖의 메일 주소를 막으므로, 커밋 작성자·committer·`Signed-off-by`에 모두 GitHub noreply 주소를 사용해야 합니다. `--no-verify`로 건너뛰지 마세요.

PR에서는 CI의 `repo rules` 작업이 같은 검사와 `Signed-off-by` 검사를 PR의 커밋에 다시 돌립니다. 병합 커밋에는 `Signed-off-by`를 요구하지 않습니다.

```bash
git config user.email '<id+username@users.noreply.github.com>'
```

## 시험

Python 시험에 필요한 패키지를 가상 환경에 설치합니다.

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install 'pytest==8.4.2' 'mcp==1.30.0' 'pyyaml==6.0.3' 'Pillow==13.0.0' 'cryptography==51.0.1'
```

바뀐 부분부터 확인합니다. `--plan`으로 실행할 단계를 먼저 보고, 옵션 없이 실행하면 바뀐 범위의 시험이 돌아갑니다.

```bash
python3 scripts/scoped_tests.py --plan
python3 scripts/scoped_tests.py
```

CI(`.github/workflows/ci.yml`)와 같은 전체 시험은 다음과 같습니다.

```bash
python -m pytest scripts/test_build_desktop.py scripts/test_check_local_server.py scripts/test_check_pr.py scripts/test_desktop_native.py scripts/test_desktop_recovery.py scripts/test_generate_web_notices.py scripts/test_install_rhwp.py scripts/test_leak_check.py scripts/test_package_local_server.py scripts/test_scoped_tests.py scripts/test_pre_push.py -q -p no:cacheprovider
PYTHONPATH=server/src:connect/src python -m pytest server/tests connect/tests -q -p no:cacheprovider
(cd apps/web && npm ci && npx playwright install --with-deps chromium && npm run test:full && npm run build && npm run test:browser:built)
(cd apps/desktop && node --test *.test.cjs)
(cd apps/intake && npm ci && npm run typecheck && npm test && npx wrangler deploy --dry-run --outdir "$(mktemp -d)")
```

CI는 이 밖에 iOS 서명 없는 빌드([방법](docs/ios-build.md#서명-없이-빌드만-확인하기))와 Windows 데스크톱 시험도 돌립니다. 두 작업은 공개 저장소에서 실행되며, 비공개 저장소에서는 `RUN_PLATFORM_CI`가 켜질 때만 실행됩니다.

웹 화면 시험은 [웹 시험 안내](docs/testing/web-test-tiers.md), 컨텍스트 커넥터의 적합성 검사는 [connect/README.md](connect/README.md)를 참고하세요.

## 작성 규칙

- 코드, 식별자, 커밋 메시지와 `README.md`의 영문 개요는 영어로 씁니다.
- 사용자에게 보이는 화면·안내 문구와 사용 안내는 한국어를 기준으로 씁니다. 문서에 화면 이름이나 상태 문구를 적을 때는 실제 코드의 문구와 일치시킵니다.
- 화면, 테마, 알림·오류·상태 문구는 [디자인 원칙](docs/design-principles.md)을 따릅니다.
- 첫 설정 3단계(「기본 설정」·「AI 고르기」·「다른 기기 접속」), 상단 계정 메뉴의 「첫 설정」·「자료·연결 설정」, 「자료 참고(읽기)」와 「위키 올리기(쓰기)」 분리, 로그인 유지 기간(내장 계정 14일/90일, 개인용 브라우저 14일)을 적을 때는 실제 경로와 동작을 먼저 확인합니다.
- 플랫폼별 현황과 실기 확인 범위는 `README.md`의 `Platform status and verification scope`를 기준으로 적으며, 확인하지 않은 기기·배포를 확인했다고 쓰지 않습니다.
- 주석과 docstring에는 작업 번호를 쓰지 않고, 동작 설명이나 변경 이력을 늘어놓지 않습니다.
- 기존 시험과 기준값을 통과시키려고 고치지 않습니다. 계약이 바뀌어 고쳐야 하면 PR에 이유를 씁니다.

## PR

- 하나의 PR에는 하나의 목적만 담습니다.
- [PR 양식](.github/pull_request_template.md)에 바뀐 점, 실행한 시험, 확인하지 못한 것을 적습니다.

## 라이선스

이 저장소는 [Apache License 2.0](LICENSE)을 따릅니다. 다른 곳의 코드나 자산을 가져오면 출처와 라이선스를 PR에 밝히고 [NOTICE](NOTICE)에 추가해 주세요. GPL·AGPL 코드는 넣지 않습니다.

## Contributing (summary)

Fixes, documentation and translations can go straight to a pull request. Discuss new features in an issue first. Use synthetic data only. The English overview describes the project, while the UI and its quoted strings are Korean; document only behavior and platform checks that match the code.
