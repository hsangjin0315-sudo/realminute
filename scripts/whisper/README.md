# 설치본용 whisper.cpp 빌드

Windows x64 설치본의 전사 도구를 VC++ 런타임 없이 만듭니다. 공식 배포 zip은 빌드에 쓴 VC++ 버전보다 오래된 런타임이 있는 PC에서 지원되지 않고, 런타임을 올리려면 관리자 승인이 필요합니다.

- 소스: [whisper.cpp](https://github.com/ggml-org/whisper.cpp) `v1.9.6` (`96ec4d9823e9d0211944172da35f9f29134af990`, MIT). 아카이브 SHA-256은 스크립트에 고정했습니다.
- 도구: llvm-mingw 20261215(UCRT, clang 23.1.8), CMake 3.31.6
- libc++ 등 컴파일러 런타임은 각 파일에 정적으로 링크합니다. 시스템 DLL과 UCRT만 필요합니다.
- CPU별 백엔드 DLL을 모두 담아 실행할 때 그 PC에 맞는 것을 고릅니다. OpenMP와 빌드 PC 전용 최적화는 끕니다.

## 빌드

Linux x86_64 또는 WSL2에서 실행합니다.

```bash
export LLVM_MINGW=<llvm-mingw 폴더>
JOBS=2 nice -n 19 bash scripts/whisper/build-static-runtime.sh ./whisper-out
```

`realminute-whisper-1.9.6-win64.zip`과 `SHA256SUMS`가 생깁니다. zip에는 시각이 들어가므로 다시 빌드하면 해시가 달라집니다.

## 확인

- 모든 `bin/` 파일의 DLL 의존은 함께 담은 DLL, 시스템 DLL, `api-ms-win-crt-*`뿐이어야 합니다. `VCRUNTIME`·`MSVCP`·`VCOMP`가 있으면 안 됩니다.
- Windows에서 `whisper-cli.exe --help`가 0으로 끝나고, 합성 음성을 `ggml-base.bin`으로 전사할 때 `load_backend: loaded CPU backend`가 나와야 합니다.
- 바이너리에 빌드한 사람의 폴더 경로가 없어야 합니다. 바이너리에 보이는 `/home/runner/...` 경로는 llvm-mingw 배포본의 것입니다.

## 설치본 빌드에 넣기

`scripts/build_desktop.py`는 zip을 `--whisper`로 받고 고정한 SHA-256과 대조합니다. 다시 빌드했다면 `WHISPER_ZIP_SHA256`, `WHISPER_BINARIES`, `WHISPER_TEXTS`와 [제3자 고지](../../docs/third-party-notices.md#windows-설치본의-whispercpp)를 함께 바꿉니다.
