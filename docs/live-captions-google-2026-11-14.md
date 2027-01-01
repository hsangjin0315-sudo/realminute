# Google 실시간 자막 도입

Google Cloud Speech-to-Text V1 `latest_long`, `ko-KR` 어댑터를 추가했다.

## 실행 조건

기본값은 자막 비활성이다. 별도 실행 환경에 `server/pyproject.toml`의 `captions-google` extra를 설치한다. 인증은 기존 ADC를 사용하며 토큰과 키를 출력하지 않는다. 어댑터는 `REALMINUTE_CAPTION_QUOTA_PROJECT`에 설정한 프로젝트를 요청별 quota project로 지정한다. 코드에 기본값은 없다. 전역 `gcloud` 설정은 변경하지 않는다.

명시적으로 자막을 켜는 자체 서버에서 다음 환경변수를 사용한다.

```bash
REALMINUTE_CAPTION_PROVIDER=google-v1
REALMINUTE_CAPTION_QUOTA_PROJECT=<your-gcp-project-id>
REALMINUTE_CAPTION_LEDGER=/home/<user>/.local/state/realminute/caption-trial-20261114.json
REALMINUTE_CAPTION_ATTEMPT_SECONDS=240
```

`REALMINUTE_CAPTION_QUOTA_PROJECT`는 필수다. Speech-to-Text API를 켜고 결제를 연결한 Google Cloud 프로젝트의 ID를 넣는다. 값이 없거나 비어 있으면 자막만 꺼지고 녹음은 그대로 동작하며, 서버 로그에 `caption-project-missing`과 설정 이름이 남는다.

이미 자막을 켠 설치는 새 판으로 올리기 전에 서비스의 환경 설정에 이 값을 추가한다. 추가한 뒤 서버를 다시 시작하고, 로그에 `caption provider disabled`가 없는지 확인한다.

교체 주기의 기본값은 240초다. 기존 서버에 `REALMINUTE_CAPTION_ATTEMPT_SECONDS`가 설정되어 있으면 그 값이 적용된다.

장부는 처음에 한 번 만든다. 실행 환경에서 다음 명령을 사용한다. 기존 장부를 삭제하거나 새 경로로 바꿔 사용량을 초기화하지 않는다.

```bash
PYTHONPATH=server/src python -m realminute.caption_budget $HOME/.local/state/realminute/caption-trial-20261114.json
```

사용 한도는 장부의 `cap_microusd`가 정한다. 새 장부는 US$70으로 시작한다. 한도를 바꿀 때는 서버를 재시작하거나 배포하지 않고 다음 명령을 실행한다. 다음 예약부터 새 한도가 적용된다.

```bash
PYTHONPATH=server/src python -m realminute.caption_budget set 80 $HOME/.local/state/realminute/caption-trial-20261114.json
```

- 금액은 US$ 단위이며 센트 둘째 자리까지 받는다. US$1 이상 US$200 이하만 받는다.
- 한도를 낮출 수는 있지만 이미 쓴 금액보다 낮출 수는 없다. 거절하면 지정할 수 있는 최저 금액을 알려 준다.
- 사용액과 시도 횟수는 그대로 남는다. 변경할 때마다 시각, 이전 값과 새 값이 장부의 `cap_changes`에 기록된다.
- 이전 판으로 되돌려 배포하기 전에는 `set 70`으로 한도를 US$70으로 돌려 둔다. 그러지 않으면 이전 판이 장부가 손상됐다고 보고 자막을 끌 수 있다.

서버는 입력을 받기 전에 `provider.warm(deadline=...)`으로 인증과 채널을 준비한다. 준비가 실패하면 자막만 비활성화한다. 직접 provider를 사용하는 시험도 첫 PCM 전에 같은 메서드를 호출한다.

웹 호스트는 기존 App root의 `data-caption-input="1"` 설정이 필요하다.

웹 배포에는 `meetings-app.js`, `meetings-app.css`, `caption-processor.js`와 `SOURCE_HASH`를 함께 제공한다. Worklet 모듈은 App 번들과 같은 디렉터리의 동일 출처 URL에서 로드한다. `script-src 'self'` 정책을 유지하며 Blob 스크립트나 보안 정책 우회는 사용하지 않는다.

## 예산과 데이터

2026-11-14 비로그 V1 가격인 분당 US$0.024를 기준으로, 매 RPC 전에 예상 최대 사용량을 예약한다. 예약은 취소·빈 결과·실패에도 반환하지 않는다. 내부 예약 상한은 장부의 한도보다 US$0.20 적으며 이 여유분은 자동 사용하지 않는다.

장부는 PCM과 문장을 저장하지 않는다. 누락·손상·가격 기준 변경 시 새 호출을 막는다. 실제 청구 확정액과 예약액은 다르며 계정의 다른 서비스 사용량은 이 장부의 통제 범위가 아니다. 가격 근거는 [Google 공식 가격표](https://cloud.google.com/speech-to-text/pricing)다.

자막을 켜기 전에 대상 프로젝트의 Speech API와 결제 연결, 데이터 로깅 비활성 상태를 Google Cloud 콘솔에서 확인한다. 자막은 RAM에만 유지하며 최종 전사와 회의록에 저장하지 않는다.
