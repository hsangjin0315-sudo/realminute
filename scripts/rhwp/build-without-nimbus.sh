#!/usr/bin/env bash
set -euo pipefail

COMMIT=d29161a12171a8dab4982089752b25414fd2bd4f   # tag v0.9.3
RUSTUP_VERSION=1.28.2
WASM_PACK_VERSION=0.15.2
WASM_BINDGEN_VERSION=0.2.127   # the wasm-bindgen version in rhwp's Cargo.lock
BINARYEN_VERSION=version_130
case "$(uname -s)-$(uname -m)" in
  Linux-x86_64)
    RUSTUP_HOST=x86_64-unknown-linux-gnu WASM_PACK_HOST=x86_64-unknown-linux-musl
    RUSTUP_SHA256=20a06e644b0d9bd2fbdbfd52d42540bdde820ea7df86e92e533c073da0cdd43c
    BINDGEN_SHA256=61d4a7dc85acfa0d2354ccc0b8361928c7e52a746d17f28ebaa795ed3dc1614a
    BINARYEN_HOST=x86_64-linux BINARYEN_SHA256=0a18362361ad05465118cd8eeb72edaeec89de6894bc283576ef4e07aa3babcc
    WASM_PACK_SHA256=2de6f571dc0dcaa5e141930310b2ac63be16d93712f74897c110399a16203adf ;;
  Darwin-arm64)
    RUSTUP_HOST=aarch64-apple-darwin WASM_PACK_HOST=aarch64-apple-darwin
    RUSTUP_SHA256=20ef5516c31b1ac2290084199ba77dbbcaa1406c45c1d978ca68558ef5964ef5
    BINDGEN_SHA256=cd93e691eb5953ace5d8ffce52a20b024077a3dac3e2215b8224136b0efb7585
    BINARYEN_HOST=arm64-macos BINARYEN_SHA256=79d3ab9f417d9e215f15f598f523d001a7d9ac1e59367e5c869fbdabd1cba72e
    WASM_PACK_SHA256=c8a41df50f9ae19ebc4eb61bbfcfc4669259c84c254bbcd815824ea229dfcb5a ;;
  *) echo "unsupported build machine: $(uname -s) $(uname -m)" >&2; exit 2 ;;
esac
ZIP_NAME=realminute-rhwp-core-0.9.3-no-nimbus.zip

here=$(cd "$(dirname "$0")" && pwd)
out=${1:?usage: build-without-nimbus.sh <output folder>}
mkdir -p "$out"
out=$(cd "$out" && pwd)
work=$(mktemp -d "${TMPDIR:-/tmp}/rm-rhwp.XXXXXX")
work=$(cd "$work" && pwd -P)
trap 'rm -rf -- "$work"' EXIT

export RUSTUP_HOME="$work/rustup" CARGO_HOME="$work/cargo" CARGO_TARGET_DIR="$work/target"
export XDG_CACHE_HOME="$work/cache" WASM_PACK_CACHE="$work/cache/wasm-pack"
export CARGO_BUILD_JOBS="${JOBS:-2}"
export PATH="$CARGO_HOME/bin:$PATH"

fetch() {
  local url=$1 sha256=$2 file=$3
  curl -sSfL --retry 3 -o "$file" "$url"
  echo "$sha256  $file" | shasum -a 256 -c --quiet -
}

mkdir -p "$work/download" "$CARGO_HOME/bin"
fetch "https://static.rust-lang.org/rustup/archive/$RUSTUP_VERSION/$RUSTUP_HOST/rustup-init" \
  "$RUSTUP_SHA256" "$work/download/rustup-init"
chmod +x "$work/download/rustup-init"
"$work/download/rustup-init" -y -q --no-modify-path --default-toolchain none
fetch "https://github.com/rustwasm/wasm-pack/releases/download/v$WASM_PACK_VERSION/wasm-pack-v$WASM_PACK_VERSION-$WASM_PACK_HOST.tar.gz" \
  "$WASM_PACK_SHA256" "$work/download/wasm-pack.tar.gz"
mkdir "$work/download/wasm-pack"
tar -xzf "$work/download/wasm-pack.tar.gz" -C "$work/download/wasm-pack" --strip-components=1
cp "$work/download/wasm-pack/wasm-pack" "$CARGO_HOME/bin/"
# wasm-pack uses these from PATH. Without them it downloads unpinned copies after the long compile.
fetch "https://github.com/wasm-bindgen/wasm-bindgen/releases/download/$WASM_BINDGEN_VERSION/wasm-bindgen-$WASM_BINDGEN_VERSION-$WASM_PACK_HOST.tar.gz" \
  "$BINDGEN_SHA256" "$work/download/wasm-bindgen.tar.gz"
mkdir "$work/download/wasm-bindgen" "$work/binaryen"
tar -xzf "$work/download/wasm-bindgen.tar.gz" -C "$work/download/wasm-bindgen" --strip-components=1
cp "$work/download/wasm-bindgen/wasm-bindgen" "$CARGO_HOME/bin/"
fetch "https://github.com/WebAssembly/binaryen/releases/download/$BINARYEN_VERSION/binaryen-$BINARYEN_VERSION-$BINARYEN_HOST.tar.gz" \
  "$BINARYEN_SHA256" "$work/download/binaryen.tar.gz"
tar -xzf "$work/download/binaryen.tar.gz" -C "$work/binaryen" --strip-components=1
export PATH="$work/binaryen/bin:$PATH"

# samples/, pdf/ and most of mydocs/ are gigabytes that the library build does not read.
git init -q "$work/src"
git -C "$work/src" remote add origin https://github.com/edwardkim/rhwp
git -C "$work/src" sparse-checkout set --no-cone '/*' '!/samples' '!/pdf' '!/mydocs' '/mydocs/manual' '/mydocs/tech/agent_roadmap'
git -C "$work/src" fetch -q --depth 1 --filter=blob:none origin "$COMMIT"
git -C "$work/src" checkout -q FETCH_HEAD
test "$(git -C "$work/src" rev-parse HEAD)" = "$COMMIT"
mkdir "$work/original"
cp -R "$work/src/src" "$work/original/src"

cat > "$work/src/src/renderer/font_metric_nimbus_roman.rs" <<'RUST'
//! Modified by RealMinute: the Nimbus Roman advance widths are removed from this build.
use super::FontMetric;
pub(super) static METRICS: [FontMetric; 0] = [];
RUST

# Panic messages keep source paths, so the build folder is renamed inside the WASM.
export RUSTFLAGS="--remap-path-prefix=$work=/rhwp-build"
(cd "$work/src" && rustup toolchain install && bash scripts/wasm-pack-locked.sh --target web --release)
(cd "$work/src" && bash scripts/prepare-npm.sh)
pkg="$work/src/pkg"
rm "$pkg/notices/data/font-metrics/nimbus-roman/URW-FONT-NOTICE.txt" "$pkg/.gitignore"
# The upstream notice says the package carries the Nimbus metrics, which this build does not.
python3 -I - "$pkg/notices/THIRD_PARTY_LICENSES.md" <<'PY'
import re, sys
from pathlib import Path
path = Path(sys.argv[1])
text, removed = re.subn(r"\n## Nimbus Roman.*?(?=\n## |\Z)", "", path.read_text(encoding="utf-8"), flags=re.S)
if removed != 1:
    raise SystemExit("Nimbus section not found in THIRD_PARTY_LICENSES.md")
path.write_text(text, encoding="utf-8")
PY
cat > "$pkg/NOTICE-RealMinute.txt" <<NOTE
Modified build of rhwp 0.9.3 (MIT, see LICENSE), made by the RealMinute project from commit
$COMMIT of https://github.com/edwardkim/rhwp.
Change: src/renderer/font_metric_nimbus_roman.rs has an empty METRICS table and no advance-width
arrays. This is not the @rhwp/core package published on npm.
NOTE
# Helvetica widths derived from Adobe's AFM files stay in the build. MustRead.html asks to retain the copyright notices.
adobe="data/font-metrics/adobe-core14"
mkdir -p "$pkg/notices/$adobe"
cp "$work/src/$adobe/MustRead.html" "$pkg/notices/$adobe/"
python3 -I - "$work/src/$adobe/MustRead.html" "$pkg/NOTICE-RealMinute.txt" <<'PY'
import re, sys
from pathlib import Path
terms = re.search(r'<td width="300">(.*?)<font', Path(sys.argv[1]).read_text(encoding="latin-1"), re.S)
if not terms:
    raise SystemExit("Adobe terms not found in MustRead.html")
with open(sys.argv[2], "a", encoding="utf-8") as notice:
    notice.write("\nHelvetica ASCII widths in this build are derived from the Adobe Core 14 AFM files.\n"
                 "Copyright (c) 1985, 1987, 1989, 1990, 1997 Adobe Systems Incorporated. All Rights Reserved.\n"
                 "Helvetica is a trademark of Linotype-Hell AG and/or its subsidiaries.\n\n"
                 + terms[1].strip() + "\n\n"
                 "The other built-in font width tables have no verified source license.\n")
PY
{
  echo "commit $COMMIT"
  (cd "$work/src" && rustc --version)
  wasm-pack --version
  wasm-bindgen --version
  wasm-opt --version
} > "$pkg/BUILDINFO.txt"

python3 -I "$here/check_no_nimbus.py" --source "$work/original" "$pkg/rhwp_bg.wasm"
if grep -rlaF "$work" "$pkg"; then echo "build folder path left in the package" >&2; exit 1; fi

python3 -I - "$pkg" "$out/$ZIP_NAME" <<'PY'
import sys, zipfile
from pathlib import Path
root = Path(sys.argv[1])
with zipfile.ZipFile(sys.argv[2], "w") as bundle:
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        info = zipfile.ZipInfo(path.relative_to(root).as_posix(), (1980, 1, 1, 0, 0, 0))
        info.external_attr = 0o644 << 16
        info.compress_type = zipfile.ZIP_DEFLATED
        bundle.writestr(info, path.read_bytes())
PY
(cd "$out" && shasum -a 256 "$ZIP_NAME" > SHA256SUMS)
cat "$out/SHA256SUMS" "$pkg/BUILDINFO.txt"
(cd "$pkg" && shasum -a 256 rhwp_bg.wasm)
