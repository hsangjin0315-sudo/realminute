# 배포용 kordoc 묶음

설치본은 [kordoc](https://github.com/chrisryugj/kordoc) `4.26.26`(MIT)과 Windows용
Node.js `22.24.0`(MIT)을 함께 담아 한글·PDF·Word 문서를 오프라인에서 Markdown으로
바꿉니다. 원본은 읽기만 하고, `KORDOC_OFFLINE=1`, `KORDOC_NO_HANCOM=1`,
`--ocr-mode off --no-images --silent` 로 실행하므로 추가 모델을 내려받지 않습니다.

- kordoc npm tarball: `https://registry.npmjs.org/kordoc/-/kordoc-4.26.26.tgz`
  SHA-256 `1447a8cc387432203ac4b4a7ac1577345d88959a00adb5c84eff8b5a2c1cdaca`
- Node.js Windows x64: `https://nodejs.org/dist/v22.24.0/node-v22.24.0-win-x64.zip`
  SHA-256 `4263b6f719b291ceec663d4416100e745429f3981e76eb97d362409e635e3366`
  (`node.exe` SHA-256 `f691be7921d1e32d13307f3ed4ef16958d2ea36b69586c5a51043cbd220ca825`)

빌드 PC에 Node.js와 npm이 필요합니다. 아래 명령으로 운영 의존성만 묶습니다.
선택 의존성(OCR·PDFium·sharp·tokenizers)과 개발 의존성은 넣지 않습니다.
검증을 마친 로컬 tarball과 이 디렉터리의 `package-lock.json`으로 `npm ci`를 실행합니다.
배포 ZIP의 npm 메타데이터에는 임시 파일 경로 대신 원본 tarball URL을 기록합니다.
설치본을 오프라인에서 조립하려면 [제3자 고지](../../docs/third-party-notices.md)에
나온 `hwp-auto-docfit.LICENSE`도 `--out` 폴더에 준비하세요.

```bash
python3 scripts/kordoc/build-bundle.py <출력-폴더>
python3 scripts/build_desktop.py --source <서버-묶음> --out <캐시> \
  --whisper <whisper.zip> --ffmpeg <ffmpeg.zip> --ffmpeg-source <source.tar.gz> \
  --electron-ffmpeg-source <electron-ffmpeg.tar.gz> \
  --kordoc <출력-폴더>/realminute-kordoc-4.26.26-win64.zip
```

묶음에는 `kordoc/LICENSE`(MIT), `kordoc/NOTICE`, `kordoc/THIRD_PARTY/`와
운영 의존성의 라이선스 파일이 그대로 들어갑니다. 설치본은
`resources\app\bin\node.exe`, `resources\app\bin\kordoc\dist\cli.js`,
`KORDOC-LICENSE.txt`, `KORDOC-THIRD-PARTY-NOTICES.txt`, `NODE-LICENSE.txt`를
담습니다. 실행 경로는 `bin\node.exe`와 `bin\kordoc\dist\cli.js`로 고정하며,
`kordoc_command()`가 `cli.js` 옆의 `bin`에서 `node.exe`를 먼저 찾습니다.

동봉 권리: kordoc은 MIT이고 파생 코드·Rust crate 고지를 `NOTICE`와
`THIRD_PARTY/`에 담고 있습니다. OCR 모델과 PII 모델은 실행 시 내려받는
구성이고 이 설치본에서는 쓰지 않으므로 배포하지 않습니다. Node.js는 MIT이며
정적으로 묶은 외부 라이브러리의 전문이 `LICENSE`에 들어 있습니다. 세부 내용은
[제3자 고지](../../docs/third-party-notices.md)를 보세요.
