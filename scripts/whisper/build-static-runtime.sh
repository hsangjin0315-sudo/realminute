#!/usr/bin/env bash
set -euo pipefail

OUT_DIR="${1:-./whisper-out}"
mkdir -p "$OUT_DIR"
OUT_DIR="$(cd "$OUT_DIR" && pwd)"

WHISPER_COMMIT="96ec4d9823e9d0211944172da35f9f29134af990"
WHISPER_REF="v1.9.6"
WHISPER_TARBALL_URL="https://codeload.github.com/ggml-org/whisper.cpp/tar.gz/${WHISPER_COMMIT}"
WHISPER_ARCHIVE_SHA256="4d46e659151f31535b3947e322a58b0c604d3cbe93dfb284294e989a19d25ad7"
JOBS="${JOBS:-2}"

: "${LLVM_MINGW:?Set LLVM_MINGW to the llvm-mingw toolchain folder}"
export PATH="$LLVM_MINGW/bin:$PATH"
CC="x86_64-w64-mingw32-clang"
CXX="x86_64-w64-mingw32-clang++"
for tool in "$CC" "$CXX" cmake make curl tar sha256sum python3; do
  command -v "$tool" >/dev/null || { echo "Missing required tool: $tool" >&2; exit 1; }
done

WORK="$(mktemp -d -p "${WORK_ROOT:-${TMPDIR:-/tmp}}" rm-whisper-build-XXXXXX)"
trap 'rm -rf "$WORK"' EXIT
SRC="$WORK/src"
BUILD="$WORK/build"
STAGE="$WORK/stage"
mkdir -p "$SRC" "$STAGE/bin"

curl -fsSL -o "$WORK/whisper.tar.gz" "$WHISPER_TARBALL_URL"
echo "${WHISPER_ARCHIVE_SHA256}  $WORK/whisper.tar.gz" | sha256sum -c -
tar -xzf "$WORK/whisper.tar.gz" -C "$SRC" --strip-components=1

# Source paths reach the binaries through __FILE__, so map them away.
PREFIX_MAP="-ffile-prefix-map=$SRC=whisper.cpp -ffile-prefix-map=$BUILD=build"
CMAKE_FLAGS=(
  -DCMAKE_SYSTEM_NAME=Windows
  -DCMAKE_SYSTEM_PROCESSOR=x86_64
  -DCMAKE_BUILD_TYPE=Release
  -DCMAKE_C_COMPILER="$CC"
  -DCMAKE_CXX_COMPILER="$CXX"
  # -static links libc++ and libunwind into each file, so no runtime DLL is needed.
  -DCMAKE_EXE_LINKER_FLAGS=-static
  -DCMAKE_SHARED_LINKER_FLAGS=-static
  -DCMAKE_MODULE_LINKER_FLAGS=-static
  -DBUILD_SHARED_LIBS=ON
  -DGGML_BACKEND_DL=ON
  -DGGML_CPU_ALL_VARIANTS=ON
  -DGGML_NATIVE=OFF
  -DGGML_OPENMP=OFF
  -DWHISPER_BUILD_TESTS=OFF
  -DWHISPER_BUILD_SERVER=OFF
)
cmake -S "$SRC" -B "$BUILD" "${CMAKE_FLAGS[@]}" \
  -DCMAKE_C_FLAGS="$PREFIX_MAP" -DCMAKE_CXX_FLAGS="$PREFIX_MAP"
cmake --build "$BUILD" --parallel "$JOBS"

find "$BUILD" \( -name whisper-cli.exe -o -name libwhisper.dll -o -name 'ggml*.dll' \) \
  -exec cp {} "$STAGE/bin/" \;
"x86_64-w64-mingw32-strip" "$STAGE"/bin/*

cp "$SRC/LICENSE" "$STAGE/LICENSE.txt"
cp "$LLVM_MINGW/LICENSE.TXT" "$STAGE/LICENSE-llvm.txt"
cp "$LLVM_MINGW/x86_64-w64-mingw32/share/mingw32/COPYING.MinGW-w64-runtime.txt" "$STAGE/LICENSE-mingw-w64.txt"
{
  echo "whisper.cpp ref: $WHISPER_REF ($WHISPER_COMMIT)"
  echo "Source URL: $WHISPER_TARBALL_URL"
  echo "Source SHA-256: $WHISPER_ARCHIVE_SHA256"
  echo "Compiler: $("$CC" --version | head -n 1)"
  echo "CMake: $(cmake --version | head -n 1)"
  echo "CMake flags:"
  printf '  %s\n' "${CMAKE_FLAGS[@]}" | sed "s#$LLVM_MINGW#<llvm-mingw>#g"
} > "$STAGE/BUILDINFO.txt"

ZIP_OUT="$OUT_DIR/realminute-whisper-1.9.6-win64.zip"
python3 - "$STAGE" "$ZIP_OUT" <<'PY'
import pathlib
import sys
import zipfile

stage, out = map(pathlib.Path, sys.argv[1:])
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as bundle:
    for path in sorted(stage.rglob("*")):
        if path.is_file():
            bundle.write(path, path.relative_to(stage).as_posix())
PY
(cd "$OUT_DIR" && sha256sum "$(basename "$ZIP_OUT")" > SHA256SUMS)
echo "Done: $OUT_DIR"
