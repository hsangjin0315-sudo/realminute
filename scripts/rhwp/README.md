# 배포용 rhwp 빌드 (Nimbus 글자 폭 제외)

`@rhwp/core` 0.9.3 npm 패키지의 WASM에는 URW Nimbus Roman(AGPL-3 + 글꼴 예외)에서 읽은 글자 폭 자료가 들어 있습니다. 설치본에는 그 표를 비운 자체 빌드를 담습니다. MIT 고지와 변경 사실은 [NOTICE](../../NOTICE)에 있습니다.

- 소스: [rhwp](https://github.com/edwardkim/rhwp) `v0.9.3`, 커밋 `d29161a12171a8dab4982089752b25414fd2bd4f`
- 바꾸는 것: `src/renderer/font_metric_nimbus_roman.rs`를 빈 `METRICS`로 교체하고, 패키지에서 `URW-FONT-NOTICE.txt`와 `THIRD_PARTY_LICENSES.md`의 Nimbus 절을 뺍니다.
- 도구: Rust 1.93.1(rhwp의 `rust-toolchain.toml`), wasm-pack 0.15.2, wasm-bindgen 0.2.127, binaryen version_130. 내려받는 도구 파일은 스크립트에 고정한 SHA-256과 대조합니다. 쓴 판본은 결과의 `BUILDINFO.txt`에 남습니다. 컴파일에는 느린 컴퓨터에서 병렬 2개로 50분쯤 걸립니다.

## 빌드

Linux x86_64(WSL2 포함) 또는 macOS arm64에서 실행합니다. `git`, `curl`, C 컴파일러, `python3`가 필요합니다. 빌드하는 컴퓨터가 다르면 결과 해시가 다를 수 있습니다. 도구와 소스는 새 임시 폴더 하나에만 두고 끝나면 지웁니다.

```bash
JOBS=2 nice -n 19 bash scripts/rhwp/build-without-nimbus.sh ./rhwp-out
```

`realminute-rhwp-core-0.9.3-no-nimbus.zip`과 `SHA256SUMS`가 생깁니다.

## 확인

빌드 스크립트는 원본 소스의 Nimbus 폭 배열(폭 4개 이상이고 값이 두 가지 이상인 것)이 WASM에 없는지 `check_no_nimbus.py`로 검사하고, 하나라도 남으면 실패합니다. 다른 글꼴 표에도 똑같이 적힌 배열은 그 표의 자료로 남으므로 세지 않고, 몇 개인지만 출력합니다. "Nimbus"라는 글꼴 이름 문자열은 남으므로 문자열 검색으로는 판정하지 않습니다.

이미 만든 파일을 다시 확인하려면 고치지 않은 rhwp 소스를 가리킵니다.

```bash
python3 -I scripts/rhwp/check_no_nimbus.py --source <rhwp 원본> <rhwp_bg.wasm 또는 meetings-app.wasm>
```

## 설치본 빌드에 넣기

웹 빌드 앞에 `npm ci`로 받은 패키지를 바꿔 넣습니다. 그 뒤의 웹 빌드, 로컬 서버 묶음, 설치본 빌드는 평소와 같습니다.

```bash
(cd apps/web && npm ci)
python3 scripts/install_rhwp.py <realminute-rhwp-core-0.9.3-no-nimbus.zip>
(cd apps/web && npm run build)
```

`scripts/install_rhwp.py`는 zip의 SHA-256을 대조합니다. `scripts/build_desktop.py`는 묶음의 `meetings-app.wasm`이 고정한 SHA-256과 다르면 멈추므로, npm 패키지로 빌드한 웹 앱은 설치본에 들어가지 않습니다. 다시 빌드해 해시가 달라지면 `install_rhwp.py`의 `RHWP_ZIP_SHA256`, `RHWP_WASM_SHA256`을 함께 바꿉니다.

`npm ci`를 다시 하면 npm 패키지로 돌아옵니다.

## 잃는 것

Nimbus Roman 글꼴을 쓰는 문서는 글자 폭을 그 글꼴의 실제 값으로 계산하지 않고 rhwp의 대체 규칙을 씁니다. 줄바꿈 위치가 원본 rhwp와 다를 수 있습니다.

다른 내장 폭 표의 출처와 라이선스는 이 빌드로 정리되지 않습니다. 남는 표와 Adobe 고지는 [제3자 고지](../../docs/third-party-notices.md#설치본의-rhwp는-자체-빌드)에 적었습니다.
