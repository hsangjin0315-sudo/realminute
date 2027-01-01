#!/usr/bin/env python3
"""Put the pinned @rhwp/core build without Nimbus Roman widths into the web app.

Run between `npm ci` and `npm run build` for a distributed build. The zip comes from
scripts/rhwp/build-without-nimbus.sh. `npm ci` brings the npm package back.
"""
import argparse
import hashlib
from pathlib import Path
import shutil
import zipfile

ROOT = Path(__file__).resolve().parents[1]
RHWP_ZIP_SHA256 = "e305088246050294e2b05645b8ba4b336a6179eccaa662a7ec8e4d7bd947aae8"
RHWP_WASM_SHA256 = "9cb4654b2b57777d1b87eafc44cbd6141f33cdb46e6b09cdb745a39ccba04129"


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def install(archive, web_root):
    if digest(archive) != RHWP_ZIP_SHA256:
        raise ValueError(f"hash mismatch: {archive.name}")
    target = web_root / "node_modules/@rhwp/core"
    if target.is_symlink() or not target.resolve().is_relative_to(web_root.resolve()) or not target.is_dir():
        raise ValueError(f"run npm ci first; expected a plain folder at {target}")
    with zipfile.ZipFile(archive) as bundle:
        shutil.rmtree(target)
        bundle.extractall(target)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--web-root", type=Path, default=ROOT / "apps/web")
    args = parser.parse_args()
    install(args.archive, args.web_root)
    print(f"Installed {args.archive.name} into {args.web_root}/node_modules/@rhwp/core")


if __name__ == "__main__":
    main()
