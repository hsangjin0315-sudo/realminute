# 웹 시험 실행

기본 `npm test`는 빠른 시험을 실행한다. 느린 Python 수신기 계약은 `test:integration`으로 실행한다. `test:full`은 양쪽을 한 번에 실행한다.

## 웹 시험을 실행한다

저장소 루트에서 `cd apps/web` 후 다음 명령을 실행한다. Node 22 이상과 WSL 같은 POSIX 셸을 사용한다.

| 명령 | 실행 범위 |
|---|---|
| `npm test` | `src/features/past/note-incarnation.test.ts`를 제외한 모든 웹 시험 파일 |
| `npm run test:integration` | 위 수신기 통합 시험 파일 1개 |
| `npm run test:full` | `src/**/*.test.ts`에 해당하는 모든 웹 시험 파일 |

전체 명령은 Node test runner를 한 번 호출해 양쪽을 검증한다.

## 수정 중에는 관련 시험을 실행한다

다음 명령은 저장소 루트에서 실행한다.

```bash
python3 scripts/scoped_tests.py --plan
python3 scripts/scoped_tests.py --focus apps/web/src/lib/live-core.test.ts --report
python3 scripts/scoped_tests.py --focus apps/web/src/features/past/note-incarnation.test.ts --report
```

`--focus`는 지정한 파일만 실행한다. 불확실할 때 쓰는 `python3 scripts/scoped_tests.py`의 웹 단계는 전체 glob(`src/**/*.test.ts`, 수신기 통합 포함)을 concurrency 1로 실행한다. `npm test`는 빠른 시험만 실행하며 기존과 같은 Node 기본 동시성을 사용한다.

메모 저장·삭제·복원·revision·공동편집·재연결 계약을 수정하면 수신기 통합 시험도 집중 실행한다. 관련 코드 수정에는 시험 파일 자체의 변경이 없어도 이 검증이 필요하다.

전체 검증이 필요하면 루트에서 `python3 scripts/scoped_tests.py --full`을 실행한다. scripts pytest, backend pytest, npm 설치, `test:full`, 빌드를 실행한다. 설치된 의존성을 재사용하고 누락되거나 lockfile이 바뀌었을 때만 다시 설치한다. 브라우저로 확인하기 전에 한 번 빌드하고 소스를 바꾼 뒤 다시 빌드한다.

## 느린 계약을 보존한다

`note-incarnation.test.ts`는 `server/tests/note_incarnation_receiver.py`를 실행한다. Python은 임시 HTTP 서버와 실제 Node 클라이언트를 연결한다. 삭제·복원 경계의 늦은 저장 거절, revision 전달, 사용자 수락 전 초안 보존, 공동편집 바이트와 재연결·기기 저장 처리를 확인한다. backend pytest가 이 파일을 자동 수집하지 않으므로 전체 웹 실행에 반드시 포함한다.

`flow-chunk-recovery.test.ts`의 Python 호출은 작은 wire helper를 검사하므로 기본 시험에 남겼다. 기본 시험을 Python 없는 순수 단위 시험이라고 부르지 않는다.

수신기의 Node 시험 1개는 Python 메서드 4개를 호출하며 그 안에서 44개 상황을 확인한다. 파일 수, runner의 시험 수, 내부 상황 수는 서로 다르다. `server/tests/note_incarnation_receiver.py` 자체가 바뀌면 scoped 실행은 backend와 web을 모두 선택한다. 공통 서버 코드의 모든 언어 간 의존성을 자동 추적하지는 않으므로 메모 계약 변경에는 위 통합 focus 지침을 따른다.

`test:full`은 Node 시험의 전체 범위다. Playwright 브라우저 시험까지 검증했다는 뜻은 아니다. 기존 `test:browser`는 브라우저 파일 12개 중 6개를 호출한다. 나머지 `info-epoch`, `memo-save-storage`, `minutes-header`, `record-start`, `shared-restore`, `user-recovery`는 별도 `node tests/<name>.browser.cjs` 실행 대상이다. 같은 checkout에서 고정 `.rmh` entry 파일을 쓰는 브라우저 시험은 동시에 실행하지 않는다.

## 분류와 실패 전파를 확인한다

scoped 실행에는 자동 재시도가 없다.

루트에서 다음 검사를 실행한다.

```bash
python3 -m pytest scripts/test_scoped_tests.py -q -p no:cacheprovider
```

분류 검사는 실제 npm scripts의 셸 확장 결과와 Node glob 결과를 비교한다. 전체 파일 목록은 기본 목록과 통합 목록의 합과 같아야 한다. 중복과 누락, npm과 scoped 실행의 분류 차이가 있으면 실패한다.
