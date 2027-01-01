#!/usr/bin/env bash
set -euo pipefail

# Minimal Windows x64 LGPL-2.1+ shared FFmpeg 9.1 + libopus cross-build script.
# Run on Linux x86_64 or WSL2 (Ubuntu 24.04 recommended).
# Does NOT run automatically; verify checksums and inspect output before shipping.

OUT_DIR="${1:-./ffmpeg-lgpl-out}"
mkdir -p "$OUT_DIR"
OUT_DIR="$(cd "$OUT_DIR" && pwd)"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

FFMPEG_REPO="https://git.ffmpeg.org/ffmpeg.git"
FFMPEG_COMMIT="b19b76de5528db185d0887a931957afbb16d3194"
FFMPEG_REF="n9.1-7-gb19b76de55"
FFMPEG_TARBALL_URL="https://codeload.github.com/FFmpeg/FFmpeg/tar.gz/${FFMPEG_COMMIT}"

OPUS_REPO="https://github.com/xiph/opus.git"
OPUS_COMMIT="f1afc4222aff7c5456d27581ec618ae64158fbe1"
OPUS_TARBALL_URL="https://codeload.github.com/xiph/opus/tar.gz/${OPUS_COMMIT}"

HOST_TRIPLET="x86_64-w64-mingw32"
JOBS="${JOBS:-$(nproc)}"

: "${FFMPEG_ARCHIVE_SHA256:?Set FFMPEG_ARCHIVE_SHA256 to the verified SHA-256 of the pinned FFmpeg source tarball}"
: "${OPUS_ARCHIVE_SHA256:?Set OPUS_ARCHIVE_SHA256 to the verified SHA-256 of the pinned libopus source tarball}"
: "${MINGW_RUNTIME_LICENSE:?Set MINGW_RUNTIME_LICENSE to COPYING.MinGW-w64-runtime.txt of the toolchain}"
[[ -s "$MINGW_RUNTIME_LICENSE" ]] || { echo "Empty or missing: $MINGW_RUNTIME_LICENSE" >&2; exit 1; }

for tool in "${HOST_TRIPLET}-gcc" "${HOST_TRIPLET}-pkg-config" autoconf automake libtool nasm make curl tar sha256sum; do
  command -v "$tool" >/dev/null || { echo "Missing required tool: $tool" >&2; exit 1; }
done

if ! command -v zip >/dev/null && ! command -v python3 >/dev/null; then
  echo "Missing required tool: zip (or python3 for zipfile fallback)" >&2
  exit 1
fi

if [[ -n "${WORK_ROOT:-}" ]]; then
  mkdir -p "$WORK_ROOT"
  WORK="$(mktemp -d -p "$WORK_ROOT" rm-ffmpeg-build-XXXXXX)"
else
  WORK="$(mktemp -d -t rm-ffmpeg-build-XXXXXX)"
fi
trap 'rm -rf "$WORK"' EXIT

PREFIX="$WORK/prefix"
# FFmpeg embeds --prefix in every binary, so it must not contain a local path.
FFMPEG_INSTALL_PREFIX="/opt/realminute-ffmpeg"
INSTALL_ROOT="$WORK/root"
STAGE="$INSTALL_ROOT$FFMPEG_INSTALL_PREFIX"
SRC="$WORK/src"
DL="$WORK/dl"
mkdir -p "$PREFIX" "$STAGE/bin" "$SRC/ffmpeg" "$SRC/opus" "$DL"

fetch_and_verify() {
  local name="$1"
  local url="$2"
  local dest="$3"
  local expected_sha="$4"
  local override_path="${5:-}"

  if [[ -n "$override_path" ]]; then
    echo "==> Using local ${name} archive: $override_path"
    cp "$override_path" "$dest"
  else
    echo "==> Downloading pinned ${name} archive"
    curl -fsSL -o "$dest" "$url"
  fi

  echo "==> Verifying ${name} archive SHA-256"
  echo "${expected_sha}  ${dest}" | sha256sum -c -
}

FFMPEG_DEST="$DL/ffmpeg-${FFMPEG_COMMIT}.tar.gz"
OPUS_DEST="$DL/opus-${OPUS_COMMIT}.tar.gz"

fetch_and_verify "FFmpeg (${FFMPEG_REF})" "$FFMPEG_TARBALL_URL" "$FFMPEG_DEST" "$FFMPEG_ARCHIVE_SHA256" "${FFMPEG_TARBALL:-}"
fetch_and_verify "libopus (${OPUS_COMMIT})" "$OPUS_TARBALL_URL" "$OPUS_DEST" "$OPUS_ARCHIVE_SHA256" "${OPUS_TARBALL:-}"

echo "==> Extracting verified sources"
tar -xzf "$OPUS_DEST" -C "$SRC/opus" --strip-components=1
tar -xzf "$FFMPEG_DEST" -C "$SRC/ffmpeg" --strip-components=1

echo "==> Patching FFmpeg configure so shared avfilter links avformat when ametadata is enabled"
python3 - "$SRC/ffmpeg/configure" <<'PY'
import sys

path = sys.argv[1]
with open(path, "r", encoding="utf-8") as f:
    text = f.read()

anchor = 'enabled amovie_filter       && prepend avfilter_deps "avformat avcodec"\n'
patch = ('# Modified by RealMinute on 2026-12-23: link avformat into shared avfilter.\n'
         'enabled ametadata_filter    && prepend avfilter_deps "avformat"\n')
if anchor not in text:
    raise SystemExit("Anchor line not found in FFmpeg configure")
if patch not in text:
    text = text.replace(anchor, anchor + patch, 1)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
PY

echo "==> Archiving corresponding sources"
tar --exclude-vcs --owner=0 --group=0 --numeric-owner -czf "$OUT_DIR/realminute-ffmpeg-9.1-lgpl-corresponding-source.tar.gz" \
  -C "$SRC" ffmpeg opus \
  -C "$SCRIPT_DIR" build-minimal-lgpl.sh README.md

{
  echo "FFMPEG_ARCHIVE_SHA256=$FFMPEG_ARCHIVE_SHA256"
  echo "OPUS_ARCHIVE_SHA256=$OPUS_ARCHIVE_SHA256"
} > "$STAGE/BUILDINFO.txt"

echo "==> Building static libopus (BSD-3-Clause)"
(
  cd "$SRC/opus"
  ./autogen.sh
  autoreconf -isf
  ./configure \
    --host="$HOST_TRIPLET" \
    --prefix="$PREFIX" \
    --disable-shared \
    --enable-static \
    --disable-extra-programs \
    --disable-doc
  make -j"$JOBS"
  make install
)

echo "==> Building minimal LGPL-2.1+ shared FFmpeg ($FFMPEG_REF)"
CONFIGURE_FLAGS=(
  --arch=x86_64
  --target-os=mingw32
  --cross-prefix="${HOST_TRIPLET}-"
  --enable-cross-compile
  --pkg-config-flags="--static"
  --prefix="$FFMPEG_INSTALL_PREFIX"
  --disable-debug
  --disable-doc
  --disable-gpl
  --disable-nonfree
  --disable-version3
  --disable-autodetect
  --enable-shared
  --disable-static
  --disable-programs
  --enable-ffmpeg
  --enable-ffprobe
  --enable-avcodec
  --enable-avformat
  --enable-avfilter
  --enable-avutil
  --enable-swresample
  --enable-libopus
  --disable-everything
  --enable-encoder=pcm_s16le,aac,libopus
  --enable-decoder=opus,vorbis,aac,mp3,mp3float,flac,pcm_s16le,pcm_s16be,pcm_s24le,pcm_s32le,pcm_f32le,pcm_u8,pcm_alaw,pcm_mulaw,libopus
  --enable-muxer=wav,webm,mp4,mov,ipod,null,pcm_s16le
  --enable-demuxer=matroska,ogg,wav,mp3,flac,mov,aac,concat,pcm_s16le
  --enable-indev=lavfi
  --enable-parser=opus,vorbis,aac,mpegaudio,flac
  --enable-filter=anullsrc,concat,silencedetect,volumedetect,ebur128,highpass,afftdn,loudnorm,aresample,asetnsamples,astats,ametadata
  --enable-protocol=file,pipe
)

(
  cd "$SRC/ffmpeg"
  PKG_CONFIG_PATH="$PREFIX/lib/pkgconfig" \
    ./configure "${CONFIGURE_FLAGS[@]}"
  make -j"$JOBS"
  make install DESTDIR="$INSTALL_ROOT"
)

echo "==> Collecting licenses and build metadata"
cp "$SRC/ffmpeg/COPYING.LGPLv2.1" "$STAGE/LICENSE.txt"
cp "$SRC/opus/COPYING" "$STAGE/LICENSE-opus.txt"
cp "$MINGW_RUNTIME_LICENSE" "$STAGE/LICENSE-mingw-w64.txt"
{
  echo "FFmpeg repo: $FFMPEG_REPO"
  echo "FFmpeg ref: $FFMPEG_REF ($FFMPEG_COMMIT)"
  echo "FFmpeg tarball URL: $FFMPEG_TARBALL_URL"
  echo "libopus repo: $OPUS_REPO"
  echo "libopus commit: $OPUS_COMMIT"
  echo "libopus tarball URL: $OPUS_TARBALL_URL"
  echo "Compiler: $("${HOST_TRIPLET}-gcc" --version | head -n 1)"
  echo "Configure flags:"
  printf '  %s\n' "${CONFIGURE_FLAGS[@]}"
} >> "$STAGE/BUILDINFO.txt"

echo "==> Packaging zip and SHA256SUMS"
ZIP_OUT="$OUT_DIR/realminute-ffmpeg-9.1-lgpl-win64-shared.zip"
rm -f "$ZIP_OUT"
if command -v zip >/dev/null; then
  (
    cd "$STAGE"
    zip -r "$ZIP_OUT" \
      bin/ffmpeg.exe bin/ffprobe.exe bin/*.dll \
      LICENSE.txt LICENSE-opus.txt LICENSE-mingw-w64.txt BUILDINFO.txt
  )
else
  python3 - "$STAGE" "$ZIP_OUT" <<'PY'
import glob
import os
import sys
import zipfile

stage, out_zip = sys.argv[1], sys.argv[2]
files = [
    os.path.join(stage, "bin", "ffmpeg.exe"),
    os.path.join(stage, "bin", "ffprobe.exe"),
    *sorted(glob.glob(os.path.join(stage, "bin", "*.dll"))),
    os.path.join(stage, "LICENSE.txt"),
    os.path.join(stage, "LICENSE-opus.txt"),
    os.path.join(stage, "LICENSE-mingw-w64.txt"),
    os.path.join(stage, "BUILDINFO.txt"),
]
with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
    for path in files:
        zf.write(path, os.path.relpath(path, stage))
PY
fi

(
  cd "$OUT_DIR"
  sha256sum realminute-ffmpeg-9.1-lgpl-win64-shared.zip \
    realminute-ffmpeg-9.1-lgpl-corresponding-source.tar.gz > SHA256SUMS
)
echo "Done: $OUT_DIR"
