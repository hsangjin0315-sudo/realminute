"""Build the offline kordoc bundle for the Windows installer.

Usage: python3 scripts/kordoc/build-bundle.py <output-folder>

Downloads the pinned kordoc npm tarball and its production dependencies with npm,
then writes realminute-kordoc-4.26.26-win64.zip and SHA256SUMS. Optional native
features (OCR, PDFium, sharp, tokenizers) are omitted: the app runs kordoc with
--ocr-mode off --no-images and KORDOC_OFFLINE=1.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

VERSION = "4.26.26"
TARBALL = f"kordoc-{VERSION}.tgz"
TARBALL_URL = f"https://registry.npmjs.org/kordoc/-/{TARBALL}"
TARBALL_SHA256 = "1447a8cc387432203ac4b4a7ac1577345d88959a00adb5c84eff8b5a2c1cdaca"
ZIP_NAME = f"realminute-kordoc-{VERSION}-win64.zip"
REQUIRED_KORDOC = ("dist/cli.js", "LICENSE", "NOTICE", "package.json", "THIRD_PARTY")


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def build(out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    tarball = out_dir / TARBALL
    if not tarball.is_file() or digest(tarball) != TARBALL_SHA256:
        urllib.request.urlretrieve(TARBALL_URL, tarball)
        if digest(tarball) != TARBALL_SHA256:
            raise ValueError(f"hash mismatch: {TARBALL}")

    with tempfile.TemporaryDirectory(prefix="rm-kordoc-") as scratch:
        work = Path(scratch)
        shutil.copyfile(tarball, work / TARBALL)
        lock = shutil.copyfile(Path(__file__).with_name("package-lock.json"), work / "package-lock.json")
        manifest = json.loads(lock.read_text(encoding="utf-8"))["packages"][""]
        (work / "package.json").write_text(json.dumps(manifest), encoding="utf-8")
        subprocess.run(["npm", "ci", "--omit=dev", "--omit=optional", "--ignore-scripts",
                        "--no-audit", "--no-fund"], cwd=work, check=True)
        package = work / "node_modules/kordoc"
        for rel in REQUIRED_KORDOC:
            if not (package / rel).exists():
                raise ValueError(f"missing kordoc member: {rel}")
        if json.loads((package / "package.json").read_text(encoding="utf-8"))["version"] != VERSION:
            raise ValueError("kordoc version mismatch")

        installed = work / "node_modules/.package-lock.json"
        metadata = json.loads(installed.read_text(encoding="utf-8"))
        metadata["packages"]["node_modules/kordoc"]["resolved"] = TARBALL_URL
        installed.write_text(json.dumps(metadata, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        target = out_dir / ZIP_NAME
        with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for path in sorted(package.rglob("*")):
                if path.is_file():
                    info = zipfile.ZipInfo(("kordoc/" + path.relative_to(package).as_posix()))
                    info.date_time = (2026, 1, 1, 0, 0, 0)
                    info.compress_type = zipfile.ZIP_DEFLATED
                    info.external_attr = 0o644 << 16
                    archive.writestr(info, path.read_bytes())
            for path in sorted((work / "node_modules").rglob("*")):
                if path.is_file() and not path.is_relative_to(package):
                    info = zipfile.ZipInfo(path.relative_to(work).as_posix())
                    info.date_time = (2026, 1, 1, 0, 0, 0)
                    info.compress_type = zipfile.ZIP_DEFLATED
                    info.external_attr = 0o644 << 16
                    archive.writestr(info, path.read_bytes())
        (out_dir / "SHA256SUMS").write_text(f"{digest(target)}  {ZIP_NAME}\n", encoding="utf-8")
        return target


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: build-bundle.py <output-folder>", file=sys.stderr)
        return 2
    print(build(Path(sys.argv[1]).resolve()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
