# 배포용 제3자 고지 만들기

소스만 공개할 때는 루트 [NOTICE](../NOTICE)로 안내합니다. 웹 빌드, 설치본, 컨테이너를 배포할 때는 함께 담는 패키지의 라이선스 전문이 필요합니다. 빌드의 `comments.legal` 설정은 `/*!`, `@license` 주석만 남기므로 그것만으로는 부족합니다.

아래 방법은 Python 표준 라이브러리만 씁니다. 배포물을 만든 바로 그 설치 상태에서, 저장소 루트에서 실행합니다. 결과 파일은 배포물에 넣고 커밋하지 않습니다.

## 웹 패키지

`npm ci`와 `npm run build`를 마친 작업장에서 실행합니다. 잠금 파일에서 개발 전용이 아닌 패키지를 모읍니다.

```bash
python3 scripts/generate_web_notices.py apps/web > THIRD_PARTY_NOTICES-web.txt
```

`scripts/generate_web_notices.py`는 잠금 파일의 개발 전용이 아닌 모든 패키지가 `node_modules/`에 설치되어 있는지 확인하고, 패키지 안의 텍스트 라이선스 파일(`.pdf` 제외)을 모읍니다. 라이선스 이름만 붙은 `LPPL`, `OFL`, `IJG`, `Unicode-3.0` 전문도 모읍니다. 개발 전용이어도 CSS가 결과물에 들어가는 `tailwindcss`는 포함합니다. 패키지 자체의 라이선스 파일이 없는 5개 패키지는 아래 [누락된 웹 패키지 라이선스 전문](#누락된-웹-패키지-라이선스-전문) 절에서 원문을 가져와 채웁니다. 설치된 패키지가 빠져 있거나 라이선스 전문을 찾을 수 없으면 오류를 출력하고 종료 코드 1로 실패합니다.

스크립트는 패키지의 하위 폴더까지 찾습니다. 2026-12-22 설치본에서는 `@astryxdesign/core`, `@astryxdesign/theme-neutral`, `@stylexjs/stylex`, `react-remove-scroll-bar`에 패키지 자체의 라이선스 전문 파일이 없었습니다. `qrcode-generator`(2026-12-23 추가)에도 없습니다. `pretendard`의 전문은 `dist/LICENSE.txt`에 있습니다.

`@astryxdesign/core`의 `THIRD_PARTY_LICENSES.md`(구문 강조 색상 출처)와 `@astryxdesign/theme-neutral`의 `figtree.LICENSE.txt`(Figtree 글꼴)는 패키지가 함께 담은 자료의 고지입니다. 출력에는 포함되지만 패키지 자체의 전문을 대신하지 않습니다.

오류 출력에 나온 패키지는 원본 저장소에서 라이선스 전문을 확인해 직접 더합니다. 모두 채우기 전에는 고지가 완성된 것으로 보지 않습니다. 패키지에 담긴 글꼴처럼 별도 라이선스 파일이 있는 자산은 따로 확인합니다.

저장소 안의 복사·개작 코드 고지(NOTICE의 1절과 글꼴)도 배포물에 함께 넣습니다.

### rhwp의 Rust 라이브러리 고지

`@rhwp/core`의 WASM에 들어간 Rust 라이브러리(crate) 전문은 npm 패키지에 없습니다. [rhwp-crate-notices.md](rhwp-crate-notices.md)에 담아 두고 고지 스크립트가 덧붙입니다. `@rhwp/core` 버전을 바꾸면 `scripts/generate_rhwp_crate_notices.py`의 `VERSION`을 맞추고 네트워크가 되는 곳에서 다시 만듭니다. 버전이 어긋나면 고지 스크립트가 실패합니다.

```bash
python3 scripts/generate_rhwp_crate_notices.py
```

목록은 rhwp 태그의 `Cargo.lock`과 각 crate의 설정에서 계산한 것이며, 빌드된 WASM에서 읽은 것이 아닙니다.

### 설치본의 rhwp는 자체 빌드

설치본의 `@rhwp/core`는 npm 패키지가 아니라 Nimbus Roman 글자 폭을 뺀 [자체 빌드](../scripts/rhwp/README.md)입니다. 웹 빌드 전에 `scripts/install_rhwp.py`로 바꿔 넣으면 고지 스크립트가 그 패키지의 `LICENSE`, `NOTICE-RealMinute.txt`, `notices/`를 모읍니다.

자체 빌드에서 뺀 것은 Nimbus Roman 폭뿐입니다. 다음 글자 폭 자료는 남아 있습니다.

- Adobe Core 14 AFM에서 만든 Helvetica ASCII 폭(`font_metrics_core14.rs`). AFM 파일은 담지 않습니다. 저작권 표시와 Adobe의 `MustRead.html` 조건 문단은 [NOTICE](../NOTICE)와 빌드의 `NOTICE-RealMinute.txt`에 그대로 담습니다.
- Arial, Calibri, Batang 등 그 밖의 내장 폭 표. 글꼴 파일이나 한컴 인쇄 결과에서 읽은 값이며 **원본 글꼴의 라이선스는 확인되지 않았습니다.** rhwp의 `font_metrics_generated.rs`는 이 파일에 있다는 것이 항목별 원본 글꼴 출처 검증을 뜻하지 않는다고 적고, 조사 장부(`font_metric_lineage_manifest.json`)는 600개 중 599개의 라이선스를 `unknown`으로 기록합니다.

### 누락된 웹 패키지 라이선스 전문

`apps/web/package-lock.json`에 기록된 버전 기준으로 확인했습니다. 해당 버전의 `LICENSE` 원문을 확인한 항목은 그대로 담았고, `react-remove-scroll-bar` 2.3.8은 아래 참고 주석과 같이 `v2.3.9` 원문을 기준으로 적었습니다.

#### `@astryxdesign/core` 0.7.17 (MIT)

- 출처: `https://raw.githubusercontent.com/meta/astryx/v0.7.17/LICENSE` (태그 `v0.7.17`, 커밋 `0b48882df9c0bf8e49c8f7306737b6972c8dcd15`)
- 참고: npm 패키지(`@astryxdesign/core/-/core-0.7.17.tgz`)에는 `packages/core/LICENSE`가 없고 `src/theme/syntax/THIRD_PARTY_LICENSES.md`만 들어 있습니다.

```text
MIT License

Copyright (c) 2026 Meta Platforms, Inc.

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

#### `@astryxdesign/theme-neutral` 0.7.17 (MIT)

- 출처: `https://raw.githubusercontent.com/meta/astryx/v0.7.17/LICENSE` (태그 `v0.7.17`, 커밋 `0b48882df9c0bf8e49c8f7306737b6972c8dcd15`)
- 참고: npm 패키지(`@astryxdesign/theme-neutral/-/theme-neutral-0.7.17.tgz`)에는 `packages/themes/neutral/LICENSE`가 없고 `fonts/figtree.LICENSE.txt`만 들어 있습니다.

```text
MIT License

Copyright (c) 2026 Meta Platforms, Inc.

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

#### `@stylexjs/stylex` 0.19.2 (MIT)

- 출처: `https://raw.githubusercontent.com/facebook/stylex/d7e6174c5384c64b87bc5fde1f57eedd7c11c5aa/LICENSE` (npm `gitHead` 커밋 `d7e6174c5384c64b87bc5fde1f57eedd7c11c5aa`, `0.19.2 (#2028)`)
- 참고: npm 패키지(`@stylexjs/stylex/-/stylex-0.19.2.tgz`)에는 라이선스 파일이 들어 있지 않습니다.

```text
MIT License

Copyright (c) Meta Platforms, Inc. and affiliates.

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

#### `react-remove-scroll-bar` 2.3.8 (MIT)

- 출처: `https://raw.githubusercontent.com/theKashey/react-remove-scroll-bar/v2.3.9/LICENSE` (태그 `v2.3.9`, 커밋 `40feef13e0eb9df430e0e425c5664de93dc2750b`; `LICENSE` 파일 최초 추가 커밋 `7301c160fd`, 2025-05-21)
- 참고:
  - npm 패키지(`react-remove-scroll-bar/-/react-remove-scroll-bar-2.3.8.tgz`, 배포일 2024-12-15)에는 라이선스 파일이 없고 `package.json`에 `license: "MIT"`만 표기되어 있습니다.
  - npm `gitHead`(`b3b1287aad81def2e2ae707274b74531b61ddbaf`)는 GitHub 원 저장소에서 404이고 `v2.3.8` 태그도 없습니다(태그는 `v2.3.7`에서 `v2.3.9`로 건너뜁니다).
  - 따라서 아래 MIT 전문은 2.3.8 패키지 자체가 아니라 원 저장소의 `v2.3.9` `LICENSE`에서 가져왔습니다.
  - `v2.3.9` 원문의 저작권 줄에는 저작권자 이메일 주소가 함께 적혀 있으나, 저장소의 `scripts/leak-guard.sh` 검사를 지키기 위해 이메일 주소 부분만 생략했습니다. 저작권 연도(`2025`), 저작권자 이름(`Anton Korzunov`), MIT 본문은 원문 그대로입니다.

```text
MIT License

Copyright (c) 2025 Anton Korzunov

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

#### `qrcode-generator` 2.0.4 (MIT)

- 출처: `https://raw.githubusercontent.com/kazuhikoarase/qrcode-generator/js2.0.4/LICENSE` (태그 `js2.0.4`, 커밋 `83b7e8fe3fddd3b0368dbafd6ce56995bd25e3c8`)
- 참고: npm 패키지에는 `LICENSE` 파일이 없습니다.

```text
MIT License

Copyright (c) 2009 Kazuhiko Arase

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## Python 패키지

Python 패키지를 배포물에 담을 때는 그 배포물의 가상 환경 Python으로 실행합니다. 간접 의존도 설치된 것은 모두 나옵니다.

```bash
.venv/bin/python - > THIRD_PARTY_NOTICES-python.txt <<'PY'
import sys
from importlib.metadata import distributions
missing = []
for dist in sorted(distributions(), key=lambda d: d.metadata["Name"].lower()):
    meta = dist.metadata
    name = meta["Name"]
    print("=" * 80)
    print(name, dist.version, meta.get("License-Expression") or meta.get("License") or "(see classifiers)")
    for line in meta.get_all("Classifier") or []:
        if line.startswith("License ::"):
            print(line)
    texts = [f for f in dist.files or [] if ".dist-info" in str(f)
             and any(w in f.name.upper() for w in ("LICENSE", "LICENCE", "COPYING", "NOTICE"))]
    for f in texts:
        print("-" * 80)
        print(f.name)
        print(f.locate().read_text(encoding="utf-8", errors="replace").strip())
    if not texts:
        missing.append(f"{name} {dist.version}")
if missing:
    print("No license text found:", *missing, sep="\n  ", file=sys.stderr)
PY
```

가상 환경에는 배포하지 않는 도구도 섞일 수 있으니 배포용으로 새로 만든 환경에서 실행합니다.

## Windows 설치본의 FFmpeg와 libopus

설치본은 RealMinute가 [빌드 절차](../scripts/ffmpeg/README.md)로 직접 만든 FFmpeg 9.1(`n9.1-7-gb19b76de55`, LGPL-2.1 이상, 공유 라이브러리)을 담습니다. GPL·nonfree·version3 구성은 껐습니다. 외부 라이브러리는 정적으로 링크한 libopus(BSD-3-Clause) 하나입니다.

`scripts/build_desktop.py`는 아래 두 파일을 로컬 경로로 받고 SHA-256이 다르면 멈춥니다.

| 파일 | SHA-256 |
|---|---|
| `realminute-ffmpeg-9.1-lgpl-win64-shared.zip` (`--ffmpeg`) | `b5956718047f0419cdfa325de0deb5c9dfa3812e5fbec3305e686c4bd03a9e15` |
| `realminute-ffmpeg-9.1-lgpl-corresponding-source.tar.gz` (`--ffmpeg-source`) | `f55924670046fb0404d9acd11cf7be2edb0ac0783b23a9b663efed8dc3271d4c` |

설치한 앱의 `resources\app` 폴더에 다음이 들어갑니다.

- `FFMPEG-LGPL-NOTICE.txt`: FFmpeg 고지와 DLL 교체 방법
- `FFMPEG-LGPL-2.1.txt`: LGPL 2.1 전문
- `LIBOPUS-COPYING.txt`: libopus 라이선스
- `FFMPEG-MINGW-W64-RUNTIME.txt`: FFmpeg 바이너리에 정적으로 링크된 MinGW-w64 런타임 고지
- `FFMPEG-BUILDINFO.txt`: 커밋, 컴파일러, `configure` 인자
- `realminute-ffmpeg-9.1-lgpl-corresponding-source.tar.gz`: 대응 소스

대응 소스는 설치본 안에 담아 바이너리와 함께 전달합니다. 별도 다운로드 주소나 서면 제공 약속에 기대지 않습니다. 설치본 없이 FFmpeg 바이너리만 따로 배포할 때는 같은 곳에서 소스 묶음도 함께 내려받게 해야 합니다. FFmpeg를 다시 빌드하면 두 파일과 빌드 스크립트의 해시를 함께 바꿉니다.

배포 페이지에도 설치본이 LGPL 2.1 이상의 FFmpeg를 쓴다고 적고 [FFmpeg 법률 안내](https://ffmpeg.org/legal.html)의 점검 항목을 확인합니다. 설치 약관([installer-terms.md](../apps/desktop/installer-terms.md))은 LGPL 구성요소와 이를 사용하는 프로그램의 수정, 그 디버깅을 위한 역공학을 금지하지 않습니다. 약관을 고칠 때 이 조건을 지킵니다. Electron `ffmpeg.dll`의 대응 소스도 설치본에 담습니다. `python3 scripts/electron_ffmpeg_source.py --out <폴더>`가 Chromium FFmpeg와 Electron 패치·빌드 설정을 고정한 커밋에서 받아 `realminute-electron-45.8.2-ffmpeg-source.tar.gz`를 만들고, `scripts/build_desktop.py`는 이를 `--electron-ffmpeg-source`로 받아 압축을 푼 tar의 SHA-256을 대조합니다. Electron을 올리면 두 커밋과 해시를 함께 바꿉니다.

FFmpeg 바이너리에는 LGPL과 별도로 고지해야 하는 코드도 컴파일돼 있습니다. libjpeg에서 온 DCT 코드(This software is based in part on the work of the Independent JPEG Group.), MIT의 libebur128·musl `scanf`·Ogg 디먹서 일부, ISC의 `x86inc.asm`·`faandct.c`이며 문구는 `FFMPEG-LGPL-NOTICE.txt`에 담습니다.

컴파일러(llvm-mingw)의 MinGW-w64 런타임 코드는 FFmpeg 바이너리에 정적으로 링크돼 있습니다. 빌드에 쓴 도구의 `COPYING.MinGW-w64-runtime.txt`를 `FFMPEG-MINGW-W64-RUNTIME.txt`로 설치본에 담습니다.

### libopus 라이선스

```text
Copyright 2001-2023 Xiph.Org, Skype Limited, Octasic,
                    Jean-Marc Valin, Timothy B. Terriberry,
                    CSIRO, Gregory Maxwell, Mark Borgerding,
                    Erik de Castro Lopo, Mozilla, Amazon

Redistribution and use in source and binary forms, with or without
modification, are permitted provided that the following conditions
are met:

- Redistributions of source code must retain the above copyright
notice, this list of conditions and the following disclaimer.

- Redistributions in binary form must reproduce the above copyright
notice, this list of conditions and the following disclaimer in the
documentation and/or other materials provided with the distribution.

- Neither the name of Internet Society, IETF or IETF Trust, nor the
names of specific contributors, may be used to endorse or promote
products derived from this software without specific prior written
permission.

THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS
``AS IS'' AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT
LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR
A PARTICULAR PURPOSE ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT OWNER
OR CONTRIBUTORS BE LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL,
EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO,
PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR
PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF
LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING
NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE OF THIS
SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.

Opus is subject to the royalty-free patent licenses which are
specified at:

Xiph.Org Foundation:
https://datatracker.ietf.org/ipr/1524/

Microsoft Corporation:
https://datatracker.ietf.org/ipr/1914/

Broadcom Corporation:
https://datatracker.ietf.org/ipr/1526/
```

## Windows 설치본의 whisper.cpp

설치본은 [빌드 절차](../scripts/whisper/README.md)로 만든 whisper.cpp `v1.9.6`(MIT)을 담습니다. `scripts/build_desktop.py`는 `--whisper`로 받은 `realminute-whisper-1.9.6-win64.zip`의 SHA-256이 `90d758bfb723ff92990df729b03c9eb353eb7d2fd4625e32bbd67ee10257b245`와 다르면 멈춥니다.

설치한 앱의 `resources\app` 폴더에 다음이 들어갑니다.

- `WHISPER-LICENSE.txt`: whisper.cpp와 ggml의 MIT 고지
- `WHISPER-THIRD-PARTY-NOTICES.txt`: whisper.cpp v1.9.6에 포함된 제3자 코드 원문 고지(YaRN MIT `Copyright (c) 2023 Jeffrey Quesnelle and Bowen Peng`, `stb_vorbis.c` MIT/Public Domain, `vec.h`의 ARM `optimized-routines` MIT 또는 Apache-2.0 WITH LLVM-exception)
- `WHISPER-LLVM-LICENSE.txt`: 정적으로 링크한 libc++ 등 LLVM 런타임의 라이선스
- `WHISPER-MINGW-W64-RUNTIME.txt`: 정적으로 링크한 MinGW-w64 런타임 고지
- `WHISPER-BUILDINFO.txt`: 커밋, 컴파일러, CMake 인자
- `WHISPER-MODEL-LICENSE.txt`: `ggml-base.bin` 모델([OpenAI Whisper](https://github.com/openai/whisper), [ggml 변환본](https://huggingface.co/ggerganov/whisper.cpp), SHA-256 `60ed5bc3dd14eea856493d334349b405782ddcaf0028d4b5df4088345fba2efe`)의 MIT 라이선스 원문(`Copyright (c) 2022 OpenAI`)

## Windows 설치본의 cryptography

설치본은 휴대폰 연결(`server[phone-link]`)용으로 `cryptography` 51.0.1(`cryptography-51.0.1-cp311-abi3-win_amd64.whl`), `cffi` 2.1.1, `pycparser` 3.12 휠을 `resources\app\python`에 담습니다.

설치한 앱의 `resources\app` 폴더에 다음이 들어갑니다.

- `CRYPTOGRAPHY-THIRD-PARTY-NOTICES.txt`: 정적으로 링크된 OpenSSL 4.1.1(Apache-2.0, `AUTHORS.md`, SHA-256·빌드 플래그)과 휠의 `cryptography-rust.cyclonedx.json`에 기록된 Rust crate 40개(내부 7개, 외부 33개) 목록 및 3절의 외부 crate 32개 원문 라이선스 고지(`self_cell 1.3.0`은 Apache-2.0 선택, 원문은 `LICENSE.APACHE`)
- `python\cryptography-51.0.1.dist-info\licenses\`(`LICENSE`, `LICENSE.APACHE`, `LICENSE.BSD`)와 `sboms\`(`sbom.json`, `cryptography-rust.cyclonedx.json`)

## Windows 설치본의 폴더 검색 연결 휠

설치본은 폴더 검색용 `mcp`와 그 의존 휠을 `resources\app\python`에 담습니다. 각 휠의 라이선스 파일은 해당 `.dist-info` 폴더에 있고, 목록은 `CONNECTOR-THIRD-PARTY-NOTICES.txt`에 있습니다.

`pydantic-core` 2.50.5와 `rpds-py` 2026.12.2는 Rust 크레이트를 컴파일해 넣은 휠이며, 휠 안의 라이선스 파일에는 크레이트의 원문이 없습니다. 그 원문은 [connector-crate-notices.md](connector-crate-notices.md)에 담고 설치본의 `docs` 폴더에 넣습니다. 크레이트 목록은 휠에 든 CycloneDX SBOM에서 읽으며, 다른 운영체제용과 빌드 전용 크레이트도 포함됩니다. Rust 표준 라이브러리는 SBOM에 없어 이 문서에도 없습니다.

두 휠의 판을 바꾸면 네트워크가 되는 곳에서 다시 만듭니다. 판이나 SHA-256이 어긋나면 `scripts/test_generate_connector_crate_notices.py`가 실패합니다.

```bash
python3 scripts/generate_connector_crate_notices.py
python3 scripts/generate_connector_crate_notices.py --check
```

## Windows 설치본의 PyYAML

설치본은 확정한 회의록을 위키 폴더에 쓰기 위해 [PyYAML](https://pyyaml.org/) 6.0.3(MIT, `pyyaml-6.0.3-cp313-cp313-win_amd64.whl`) 휠을 `resources\app\python`에 담습니다. 라이선스 원문은 `python\pyyaml-6.0.3.dist-info\licenses\LICENSE`입니다.

## Windows 설치본에 내려받아 담는 전문과 소스

`scripts/build_desktop.py`는 아래 파일을 공식 배포처에서 받아 고정한 SHA-256과 대조한 뒤 `resources\app`에 담습니다.

- `GPL-3.0.txt`: psycopg의 LGPL 3.0이 전제하는 GPL 3.0 전문([gnu.org](https://www.gnu.org/licenses/gpl-3.0.txt))
- `POSTGRESQL-LICENSE.txt`: libpq 18.4의 `COPYRIGHT`
- `PYTHON-THIRD-PARTY-NOTICES.txt`: CPython `v3.13.17`의 `Doc/license.rst`. Windows에 컴파일되지 않는 항목도 그대로 담습니다.
- `psycopg-3.3.9-source.tar.gz`: psycopg 3.3.9 태그의 소스와 빌드 스크립트

빌드는 설치 약관, `NOTICE`, 설치본 고지 파일이 이름을 적은 문서(`.md`·`.txt`·`.html`)와 소스 묶음(`.tar.gz`)이 없으면 멈춥니다. 휠 안의 라이선스 파일은 휠을 풀 때 따로 확인합니다. psycopg를 올리면 휠, 소스, libpq 라이선스와 `PSYCOPG-LGPL-NOTICE.txt`를 함께 바꿉니다.

## Windows 설치본의 restic

설치본은 백업 도구 [restic](https://github.com/restic/restic) 0.20.0(BSD-2-Clause)의 공식 Windows 실행 파일을 `resources\app\bin\restic.exe`로 담습니다. RealMinute는 restic의 저작자가 아니며 파일을 고치지 않습니다. `scripts/build_desktop.py`는 아래 파일을 받아 SHA-256이 다르면 멈춥니다.

| 파일 | SHA-256 |
|---|---|
| `https://github.com/restic/restic/releases/download/v0.20.0/restic_0.20.0_windows_amd64.zip` | `bba9061c3dce081701ab353ec8cb73a78be73b71a538aad560f2d1067602b7fe` |

해시는 [v0.20.0 릴리스](https://github.com/restic/restic/releases/tag/v0.20.0)(2026-11-19)의 `SHA256SUMS`와 GitHub 자산 digest에서 확인했고, 2026-12-24에 내려받은 파일의 값과 같았습니다. 같은 날 `SHA256SUMS.asc` 서명도 restic.net에 공개된 키(지문 `CF8F18F2844575973F79D4E191A6868BD3F7A907`)로 검증했습니다. 빌드는 서명을 검증하지 않고 고정한 SHA-256만 확인합니다.

설치한 앱의 `resources\app` 폴더에 [restic-notices.md](restic-notices.md)가 `RESTIC-THIRD-PARTY-NOTICES.txt`로 들어갑니다. restic, Go 1.27.4 런타임과 표준 라이브러리, 정적으로 링크된 Go 모듈 88개의 라이선스·NOTICE·PATENTS 원문입니다. 라이선스 파일 없이 링크된 패키지의 소스 파일 머리에만 적힌 허가 문구와, 실행 파일에 든 Unicode·CLDR 표(Unicode-3.0)와 HTML 문자 이름표(WHATWG)의 라이선스도 함께 담습니다. restic이나 해시를 올리면 `python3 scripts/generate_restic_notices.py`로 다시 만들고 이 절의 표를 함께 고칩니다.

`github.com/hashicorp/golang-lru/v2` 2.0.7은 MPL-2.0입니다. 고치지 않은 원본 소스는 <https://proxy.golang.org/github.com/hashicorp/golang-lru/v2/@v/v2.0.7.zip>에서 받을 수 있으며, 설치본의 고지에도 이 주소를 적습니다.

`golang.org/x/net`에는 MPL-2.0인 Public Suffix List가 데이터로 변환되어 들어 있습니다. 원본 목록은 <https://raw.githubusercontent.com/publicsuffix/list/d6c92f1bbb7433e5db7b8405c25d4035fb8ff376/public_suffix_list.dat>에서 받을 수 있으며, 설치본의 고지에도 이 주소를 적습니다.

### restic 라이선스

```text
BSD 2-Clause License

Copyright (c) 2014, Alexander Neumann
All rights reserved.

Redistribution and use in source and binary forms, with or without
modification, are permitted provided that the following conditions are met:

* Redistributions of source code must retain the above copyright notice, this
  list of conditions and the following disclaimer.

* Redistributions in binary form must reproduce the above copyright notice,
  this list of conditions and the following disclaimer in the documentation
  and/or other materials provided with the distribution.

THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE
DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE LIABLE
FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL
DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR
SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER
CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY,
OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
```

### 정적으로 링크된 Go 모듈

실행 파일에 기록된 빌드 정보에서 읽은 목록입니다. 라이선스 이름은 함께 담긴 원문의 문구로 분류했습니다.

| 라이선스 | 모듈 |
|---|---|
| Apache-2.0 | `cloud.google.com/go/auth v0.24.1-0.20261001053825-dbc26066f70a`, `cloud.google.com/go/auth/oauth2adapt v0.3.1`, `cloud.google.com/go/compute/metadata v0.10.0`, `cloud.google.com/go/iam v1.14.0`, `cloud.google.com/go/monitoring v1.30.0`, `cloud.google.com/go/storage v1.69.0`, `github.com/Backblaze/blazer v0.9.0`, `github.com/GoogleCloudPlatform/opentelemetry-operations-go/detectors/gcp v1.35.0`, `github.com/GoogleCloudPlatform/opentelemetry-operations-go/exporter/metric v0.57.0`, `github.com/GoogleCloudPlatform/opentelemetry-operations-go/internal/resourcemapping v0.57.0`, `github.com/apache/arrow-go/v18 v18.7.0`, `github.com/go-logr/logr v1.4.4`, `github.com/go-logr/stdr v1.2.2`, `github.com/google/flatbuffers v25.12.19+incompatible`, `github.com/google/s2a-go v0.1.11`, `github.com/googleapis/enterprise-certificate-proxy v0.3.25`, `github.com/inconshreveable/mousetrap v1.1.0`, `github.com/kylelemons/godebug v1.1.0`, `github.com/minio/crc64nvme v1.1.1`, `github.com/minio/minio-go/v7 v7.4.1`, `github.com/peterbourgon/unixtransport v0.0.7`, `github.com/spf13/cobra v1.10.2`, `go.opentelemetry.io/auto/sdk v1.2.1`, `go.opentelemetry.io/contrib/detectors/gcp v1.45.0`, `go.opentelemetry.io/contrib/instrumentation/google.golang.org/grpc/otelgrpc v0.68.0`, `go.opentelemetry.io/contrib/instrumentation/net/http/otelhttp v0.69.0`, `go.opentelemetry.io/otel v1.47.0`, `go.opentelemetry.io/otel/log v1.47.0`, `go.opentelemetry.io/otel/metric v1.47.0`, `go.opentelemetry.io/otel/sdk v1.47.0`, `go.opentelemetry.io/otel/sdk/metric v1.47.0`, `go.opentelemetry.io/otel/trace v1.47.0`, `go.yaml.in/yaml/v3 v3.0.5`, `google.golang.org/genproto v0.0.0-20261012220534-4341edf3f941`, `google.golang.org/genproto/googleapis/api v0.0.0-20261012220534-4341edf3f941`, `google.golang.org/genproto/googleapis/rpc v0.0.0-20261104224025-d1e00e9f33ab`, `google.golang.org/grpc v1.85.0`, `gopkg.in/ini.v1 v1.67.3` |
| Apache-2.0 + BSD | `cloud.google.com/go v0.123.0`, `github.com/minio/md5-simd v1.1.2` |
| Apache-2.0 + BSD + MIT | `github.com/klauspost/compress v1.20.3` |
| BSD | `github.com/ProtonMail/go-crypto v1.5.2`, `github.com/cloudflare/circl v1.6.3`, `github.com/google/uuid v1.6.0`, `github.com/googleapis/gax-go/v2 v2.27.0`, `github.com/klauspost/crc32 v1.3.0`, `github.com/kr/fs v0.1.0`, `github.com/pierrec/lz4/v4 v4.1.28`, `github.com/pkg/browser v0.0.0-20240102092130-5ac0b6a4141c`, `github.com/pkg/errors v0.9.1`, `github.com/pkg/sftp v1.13.11`, `github.com/restic/chunker v0.5.0`, `github.com/russross/blackfriday/v2 v2.1.0`, `github.com/spf13/pflag v1.0.10`, `github.com/zeebo/xxh3 v1.1.0`, `golang.org/x/crypto v0.58.0`, `golang.org/x/exp v0.0.0-20260813180055-c1d0aacb2297`, `golang.org/x/net v0.62.0`, `golang.org/x/oauth2 v0.38.0`, `golang.org/x/sync v0.25.0`, `golang.org/x/sys v0.49.0`, `golang.org/x/term v0.47.0`, `golang.org/x/text v0.43.0`, `golang.org/x/time v0.16.0`, `google.golang.org/api v0.313.0`, `google.golang.org/protobuf v1.36.12` |
| BSD + MPL-2.0 | `github.com/hashicorp/golang-lru/v2 v2.0.7` |
| MIT | `github.com/Azure/azure-sdk-for-go/sdk/azcore v1.23.1`, `github.com/Azure/azure-sdk-for-go/sdk/azidentity v1.14.1`, `github.com/Azure/azure-sdk-for-go/sdk/internal v1.12.0`, `github.com/Azure/azure-sdk-for-go/sdk/storage/azblob v1.8.1`, `github.com/AzureAD/microsoft-authentication-library-for-go v1.8.0`, `github.com/Microsoft/go-winio v0.6.2`, `github.com/cenkalti/backoff/v4 v4.3.0`, `github.com/cespare/xxhash/v2 v2.3.0`, `github.com/cpuguy83/go-md2man/v2 v2.0.6`, `github.com/dustin/go-humanize v1.0.1`, `github.com/elithrar/simple-scrypt v1.4.1`, `github.com/felixge/httpsnoop v1.1.0`, `github.com/go-ole/go-ole v1.3.0`, `github.com/goccy/go-json v0.10.6`, `github.com/golang-jwt/jwt/v5 v5.3.1`, `github.com/klauspost/cpuid/v2 v2.4.0`, `github.com/ncw/swift/v2 v2.0.5`, `github.com/philhofer/fwd v1.2.0`, `github.com/rs/xid v1.6.0`, `github.com/tinylib/msgp v1.6.4`, `go.uber.org/automaxprocs v1.6.0` |

## Windows 설치본의 kordoc과 Node.js

설치본은 앱에서 한글(HWP·HWPX)·PDF·Word 자료를 Markdown 사본으로 바꾸기 위해
[kordoc](https://github.com/chrisryugj/kordoc) `4.26.26`(MIT,
`Copyright (c) 2026 chrisryugj`)과 [Node.js](https://nodejs.org/) `22.24.0`
Windows x64(MIT, `Copyright Node.js contributors`·`Copyright Joyent, Inc.`)을
동봉합니다. 변환은 `KORDOC_OFFLINE=1`, `KORDOC_NO_HANCOM=1`,
`--ocr-mode off --no-images --silent` 로 실행하므로 추가 모델을 내려받지 않습니다.

`scripts/kordoc/build-bundle.py`는 SHA-256을 확인한 로컬 tarball과
`scripts/kordoc/package-lock.json`의 운영 의존성으로 ZIP을 만듭니다.
`scripts/build_desktop.py`는 ZIP의 SHA-256을 확인한 뒤 압축을 풀고 실행 파일과 고지를 검사합니다.

| 파일 | SHA-256 |
|---|---|
| `kordoc-4.26.26.tgz` | `1447a8cc387432203ac4b4a7ac1577345d88959a00adb5c84eff8b5a2c1cdaca` |
| `realminute-kordoc-4.26.26-win64.zip` | `2ce587bd21a51796316be5cb4e320c862eb813b6beebefd4a897dbade7ddbfae` |
| `kordoc/dist/cli.js` (묶음 안, 빌드가 대조) | `d38b56149ce61478443871ce455d4de2e0ac77c2d90a82646d8b1e9420f4c28c` |
| `node-v22.24.0-win-x64.zip` | `4263b6f719b291ceec663d4416100e745429f3981e76eb97d362409e635e3366` |
| `node.exe` (zip 안) | `f691be7921d1e32d13307f3ed4ef16958d2ea36b69586c5a51043cbd220ca825` |
| [`hwp-auto-docfit.LICENSE`](https://github.com/haijun93/HWP_AutoDocFit/blob/791b31af8ba66b726292def12d1f6f5740143396/LICENSE) | `9622e3874ecab83ce3c7f789b3f326a63b576d1df5136615a0a091bbcf88ed85` |

설치한 앱의 `resources\app` 폴더에 다음이 들어갑니다.

- `bin\node.exe`, `NODE-LICENSE.txt`: Node.js MIT 전문과 정적으로 링크한 외부 라이브러리(Acorn, c-ares, ICU, brotli, zstd, nghttp2, OpenSSL 등)의 원문 고지
- `bin\kordoc\dist\cli.js`, `bin\kordoc\`, `bin\node_modules\`: 수정하지 않은 kordoc과 운영 의존성(각 패키지 라이선스 파일 포함)
- `KORDOC-LICENSE.txt`: kordoc MIT 전문
- `KORDOC-THIRD-PARTY-NOTICES.txt`: kordoc의 `NOTICE` 전문(OpenDataLoader PDF, PDF.js, hayro, hml-equation-parser, rhwp, Quick-xml, memchr 등 파생 코드와 crate 고지)

고지의 `THIRD_PARTY/`는 `bin/kordoc/THIRD_PARTY/`입니다. npm 묶음에 없는
`hwp-auto-docfit.LICENSE`는 위 원문을 별도로 검증해 이 폴더에 넣습니다.
`rust/hayro-pdf/vendor/hayro-syntax/KORDOC-CHANGES.md`는 kordoc 소스 트리의 변경 기록입니다.

동봉 권리: kordoc MIT와 Node.js MIT는 저작권·허가 전문을 함께 담으면 재배포할 수
있습니다. kordoc `NOTICE`가 가리키는 `THIRD_PARTY/`의 라이선스 전문도 그대로
담습니다. 선택 의존성(OCR용 ONNX 모델·PaddleOCR·Pix2Text, PDFium, sharp,
libheif-js, HuggingFace 토크나이저)과 실행 시 내려받는 모델 가중치는 묶지 않습니다.
HF 모델을 켜지 않으므로 AGPL 계열 YOLOv8 가중치나 Schift 라이선스 모델은 배포하지
않습니다. kordoc이나 Node.js 판을 올리면 `scripts/kordoc/README.md`의 고정값과 이 절의
표를 함께 바꿉니다.

## 이 방법에 들어가지 않는 것

Python 실행기, 위에서 다룬 설치본 밖의 FFmpeg, 전사 엔진과 모델, AI CLI처럼 패키지 관리자 밖에서 담는 것은 각각의 라이선스와 소스 제공 조건을 따로 확인합니다.
