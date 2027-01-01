# FFmpeg 9.1 + libopus 최소 LGPL-2.1+ shared 빌드 절차

RealMinute Windows x64 설치본용 최소 FFmpeg 빌드 절차입니다. 기존 `FFmpeg-Builds`의 ~90여 개 외부 라이브러리 대신 **FFmpeg 본체 + `libopus` 1개만** 포함하고, GPL·nonfree를 비활성화해 **LGPL-2.1+**(동적 DLL 교체 가능) 상태로 배포하는 것이 목적입니다.

> 설치본에 고정한 산출물은 WSL2에서 llvm-mingw(clang 23.1.8)로 빌드합니다. 5절의 확인을 통과한 산출물만 고정합니다.

## 1. 고정 판본과 SHA-256

| 구성요소 | 공식 저장소 | 고정 판본 / 커밋 | 라이선스 | 소스 아카이브 SHA-256 |
|---|---|---|---|---|
| FFmpeg | `https://git.ffmpeg.org/ffmpeg.git` | `n9.1-7-gb19b76de55` (`b19b76de5528db185d0887a931957afbb16d3194`) | LGPL-2.1+ | `aab7b57247ee1720666494eb857fe779e43ff41284c897ac08f9b64de5b0b3e5` (`codeload.github.com/FFmpeg/FFmpeg/tar.gz/b19b76de5528db185d0887a931957afbb16d3194`) |
| libopus | `https://github.com/xiph/opus.git` | `f1afc4222aff7c5456d27581ec618ae64158fbe1` (`FFmpeg-Builds` `c749f2e6531e`의 `scripts.d/50-libopus.sh` 기준) | BSD-3-Clause | `4d905fc26579de9a034bd6179422a7b87bdb5c0c8b579f45b8e83095ced7ce6d` (`codeload.github.com/xiph/opus/tar.gz/f1afc4222aff7c5456d27581ec618ae64158fbe1`) |
| 교차 컴파일 도구 | Ubuntu 24.04 LTS `gcc-mingw-w64-x86-64-posix`, `binutils-mingw-w64-x86-64`, `autoconf`, `automake`, `libtool`, `pkg-config`, `nasm`, `make`, `git` (또는 사용자 폴더 `llvm-mingw` + autotools/`pkgconf`/`nasm`) | 빌드 시점 버전·해시 고정 필요 | GPL-3.0 (빌드 도구, 배포물 미포함) | 빌드 환경에서 기록 |

- FFmpeg 커밋 검증 근거: `git.ffmpeg.org`의 `n9.1` 태그 커밋(`74e4393595cf2b5857f0da925c4e0dd74ea306e5`)에서 7커밋 앞선 `b19b76de5528db185d0887a931957afbb16d3194`(`avcodec/libx265: set has_b_frames`)를 `FFmpeg/FFmpeg` 미러 compare API로 확인했습니다.

## 2. 빌드 장비 추천 및 요구 사양

| 장비 | 평가 | 근거 |
|---|---|---|
| **Linux x86_64 (권장 1순위)** | **추천** | Ubuntu/Debian 계열에서 `mingw-w64` 패키지와 `nasm`을 바로 설치해 네이티브 x86_64 속도로 안정적으로 교차 빌드 가능. CI 재현도 쉬움. |
| **Windows의 WSL2 (Ubuntu x86_64)** | **추천 (2순위)** | Linux와 동일한 스크립트를 그대로 쓰고, 빌드 직후 같은 Windows PC에서 `ffmpeg.exe`·`ffprobe.exe` 실행 검증까지 바로 이어서 할 수 있음. |

- **최소 요구 사양(추정)**: 디스크 여유 **10 GB 이상**(소스·중간 오브젝트·산출물·대응 소스 아카이브 포함; 최소 빌드라 ~2~4 GB로 끝날 가능성이 높으나 여유 확보 권장), RAM **4 GB 이상**(병렬 `-j2`~`-j4` 기준), 2코어 이상 x86_64 CPU.

## 3. 제품이 쓰는 FFmpeg 기능 근거 (`--disable-everything` 허용 목록)

아래 목록은 `server/src/realminute/`의 실제 호출에서 추출했습니다.

| 분류 | 옵션 | 코드 근거 (`file:line`) |
|---|---|---|
| **인코더** | `pcm_s16le` | `server/src/realminute/transcribe.py:3593` (`-c:a pcm_s16le` WAV 변환) |
| | `aac` | `server/src/realminute/recording/session.py:1606`, `server/src/realminute/transcribe.py:1728`, `server/src/realminute/transcribe.py:2431` |
| | `libopus` | `server/src/realminute/recording/audio.py:333`, `server/src/realminute/recording/audio.py:381` |
| **muxer** | `wav`, `webm`, `mp4`/`mov`/`ipod`(m4a), `null`, `pcm_s16le`(포맷명 `s16le`) | `transcribe.py:3593`(wav), `audio.py:333,381`(webm), `transcribe.py:1728,1753`(m4a/ipod), `audio.py:314`·`backup_merge.py:198`·`transcribe.py:1695,2191,2283,2308`(null), `backup_merge.py:183`(s16le) |
| **demuxer** | `matroska`(=webm), `ogg`, `wav`, `mp3`, `flac`, `mov`(=mp4/m4a/3gp/3g2/mj2), `aac`, `concat`, `pcm_s16le`(포맷명 `s16le`), `lavfi`(indev) | `server/src/realminute/media_process.py:9` (`FORMATS`), `media_process.py:55` (`lavfi`), `media_process.py:58` (`concat`), `media_process.py:63` (`s16le`), `recovery_candidate.py:186` (`matroska`) |
| **디코더** | `opus`, `vorbis`, `aac`, `mp3`, `mp3float`, `flac`, `pcm_s16le`, `pcm_s16be`, `pcm_s24le`, `pcm_s32le`, `pcm_f32le`, `pcm_u8`, `pcm_alaw`, `pcm_mulaw`, `libopus`(또는 내장 `opus`) | 위 컨테이너(`FORMATS`)에 통상 담기는 회의 음성 코덱. (실제 샘플로 미확인 시 추가) |
| **파서** | `opus`, `vorbis`, `aac`, `mpegaudio`, `flac` | 위 demuxer/디코더 스트림 프레이밍 |
| **필터** | `anullsrc`, `concat`, `silencedetect`, `volumedetect`, `ebur128`, `highpass`, `afftdn`, `loudnorm`, `aresample`, `asetnsamples`, `astats`, `ametadata` | `audio.py:332`(anullsrc), `audio.py:380`(concat), `session.py:2803`·`transcribe.py:2113,2217`(silencedetect), `transcribe.py:2191,2217,2308`(volumedetect), `transcribe.py:2283`(ebur128), `transcribe.py:2410`(highpass), `transcribe.py:2411`(afftdn), `transcribe.py:2413`(loudnorm), `transcribe.py:2326`(aresample), `backup_merge.py:197`·`transcribe.py:2326`(asetnsamples), `backup_merge.py:197`·`transcribe.py:2218,2327`(astats), `backup_merge.py:198`·`transcribe.py:2328`(ametadata) |
| **프로토콜** | `file`, `pipe` | `media_process.py:47` (`-protocol_whitelist file`), `audio.py:314,333`·`transcribe.py:1695` (`pipe:1`), `recovery_candidate.py:257` |

- **GPL·nonfree 비활성**: `--disable-gpl --disable-nonfree --disable-version3` (GPL 및 LGPL-3.0 전환 방지, LGPL-2.1+ 유지)
- **자동 외부 라이브러리 탐색 차단**: `--disable-autodetect` (의도치 않은 외부 라이브러리 링크 차단)
- **공유 라이브러리**: `--enable-shared --disable-static` (`avcodec-*.dll` 등 생성)
- **주의 (`ebur128`, `afftdn`, `loudnorm`, `libopus`)**: 실제 `n9.1-7-gb19b76de55`에서 `--disable-gpl --disable-nonfree --disable-version3` 조합으로 위 필터가 모두 켜지는지는 첫 빌드 시 `./configure` 출력과 `ffmpeg.exe -filters`로 반드시 확인해야 합니다.

## 4. 빌드 실행 및 대응 소스·라이선스 묶음 생성

Linux x86_64 또는 WSL2에서 실행합니다. 스크립트는 지정한 SHA-256과 소스 아카이브를 실제로 대조(`sha256sum -c`)하고, 불일치 시 즉시 중단합니다.

```bash
export FFMPEG_ARCHIVE_SHA256=aab7b57247ee1720666494eb857fe779e43ff41284c897ac08f9b64de5b0b3e5
export OPUS_ARCHIVE_SHA256=4d905fc26579de9a034bd6179422a7b87bdb5c0c8b579f45b8e83095ced7ce6d
export MINGW_RUNTIME_LICENSE=<llvm-mingw>/x86_64-w64-mingw32/share/mingw32/COPYING.MinGW-w64-runtime.txt
bash scripts/ffmpeg/build-minimal-lgpl.sh ./ffmpeg-lgpl-out
```

선택 환경변수:
- `JOBS`: 병렬 빌드 작업 수 (기본값 `$(nproc)`, 저부하 빌드 시 `JOBS=2` 권장)
- `WORK_ROOT`: 임시 작업 디렉터리 상위 경로 (미지정 시 시스템 기본 `mktemp -d`)
- `FFMPEG_TARBALL`, `OPUS_TARBALL`: 이미 내려받은 소스 아카이브 경로 (지정 시에도 SHA-256 대조 필수)

스크립트는 다음 산출물을 `ffmpeg-lgpl-out/`에 만듭니다.

- `realminute-ffmpeg-9.1-lgpl-win64-shared.zip`: `bin/ffmpeg.exe`, `bin/ffprobe.exe`, `bin/*.dll`, `LICENSE.txt`(FFmpeg LGPL-2.1+ 전문), `LICENSE-opus.txt`(BSD-3-Clause 전문), `LICENSE-mingw-w64.txt`(정적 링크되는 MinGW-w64 런타임 고지), `BUILDINFO.txt`(정확한 `configure` 인자·커밋·도구 버전)
- `realminute-ffmpeg-9.1-lgpl-corresponding-source.tar.gz`: FFmpeg + libopus 소스 스냅샷과 `build-minimal-lgpl.sh`, `README.md`
- `SHA256SUMS`: 위 두 파일의 SHA-256

## 5. 산출물 검증 명령 (Windows 또는 Wine/WSL)

```powershell
# 1) configure 옵션에 --disable-gpl --disable-nonfree --enable-shared --enable-libopus 확인
.\ffmpeg.exe -buildconf

# 2) 필수 인코더 확인 (pcm_s16le, aac, libopus)
.\ffmpeg.exe -hide_banner -encoders | Select-String "pcm_s16le|aac|libopus"

# 3) 필수 디코더·포맷·프로토콜 확인
.\ffmpeg.exe -hide_banner -formats | Select-String "webm|matroska|ogg|wav|mp3|flac|mov|aac|concat|s16le|null|ipod"
.\ffmpeg.exe -hide_banner -protocols | Select-String "file|pipe"

# 4) 필수 필터 12종 확인
.\ffmpeg.exe -hide_banner -filters | Select-String "anullsrc|concat|silencedetect|volumedetect|ebur128|highpass|afftdn|loudnorm|aresample|asetnsamples|astats|ametadata"

# 5) GPL 미포함 확인 (출력에 enable-gpl, enable-nonfree, libx264, libx265가 없어야 함)
.\ffmpeg.exe -version
```

추가로 Linux 빌드 환경에서 `x86_64-w64-mingw32-objdump -p dist/bin/ffmpeg.exe | grep "DLL Name"`으로 시스템 DLL(`KERNEL32.dll` 등)과 FFmpeg LGPL DLL(`av*.dll`, `sw*.dll`) 외에 의도치 않은 외부 DLL이 없는지 확인합니다.

## 6. 설치본 빌드에 넣기

`scripts/build_desktop.py`는 zip을 `--ffmpeg`로, 대응 소스 묶음을 `--ffmpeg-source`로 받고 고정한 SHA-256과 대조합니다. 다시 빌드했다면 `FFMPEG_ZIP_SHA256`, `FFMPEG_SOURCE_SHA256`, DLL 이름(`FFMPEG_BINARIES`), 담는 문서(`FFMPEG_TEXTS`)와 [제3자 고지](../../docs/third-party-notices.md#windows-설치본의-ffmpeg와-libopus)를 함께 바꿉니다.
