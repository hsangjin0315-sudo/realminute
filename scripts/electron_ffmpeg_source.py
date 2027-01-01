"""Bundle the corresponding source of Electron's ffmpeg.dll."""
import argparse
import gzip
import hashlib
import io
from pathlib import Path
import subprocess
import tarfile
import tempfile

ELECTRON_VERSION = "45.8.2"
NAME = f"realminute-electron-{ELECTRON_VERSION}-ffmpeg-source.tar.gz"
FFMPEG_REPOSITORY = "https://chromium.googlesource.com/chromium/third_party/ffmpeg"
FFMPEG_COMMIT = "9db86ce5b5b454dfc96c435f9f0723012980c37f"
ELECTRON_REPOSITORY = "https://github.com/electron/electron"
ELECTRON_COMMIT = "829b69e8cb3579771a0412e5ba35f46aabc55de8"
ELECTRON_PATHS = ("LICENSE", "patches/ffmpeg", "build/args/all.gn", "build/args/release.gn",
                  "build/args/ffmpeg.gn")
README = f"""Corresponding source of ffmpeg.dll in Electron {ELECTRON_VERSION} (win32-x64)

ffmpeg/    {FFMPEG_REPOSITORY}
           commit {FFMPEG_COMMIT}, without patches.
           Chromium 156.0.8078.159 names this commit in its DEPS file.
           Build files: BUILD.gn, ffmpeg_generated.gni, chromium/config/.
electron/  {ELECTRON_REPOSITORY}
           tag v{ELECTRON_VERSION}, commit {ELECTRON_COMMIT}.
           patches/ffmpeg/ holds the changes Electron applies to ffmpeg/, in the
           order listed in patches/ffmpeg/.patches.
           build/args/release.gn (which imports all.gn) holds the settings of
           the release build. build/args/ffmpeg.gn is for Electron's separate
           download without proprietary codecs, which RealMinute does not ship.

ffmpeg.dll is built inside a Chromium checkout with GN and Ninja:
https://www.electronjs.org/docs/latest/development/build-instructions-gn
A rebuilt ffmpeg.dll can replace the one next to RealMinute.exe.
"""


def git(repository, *args):
    return subprocess.check_output(["git", "-C", str(repository), "-c", "core.autocrlf=false", *args])


def fetch(work, url, commit):
    subprocess.run(["git", "init", "--quiet", str(work)], check=True)
    git(work, "fetch", "--quiet", "--depth", "1", url, commit)


def bundle(trees, out):
    buffer = io.BytesIO()
    with tarfile.open(mode="w", fileobj=buffer, format=tarfile.PAX_FORMAT) as target:
        readme = tarfile.TarInfo("README.txt")
        data = README.encode("utf-8")
        readme.size = len(data)
        target.addfile(readme, io.BytesIO(data))
        for prefix, blob in trees:
            with tarfile.open(fileobj=io.BytesIO(blob)) as source:
                for item in source:
                    info = tarfile.TarInfo(f"{prefix}/{item.name}")
                    info.type, info.mode, info.size, info.linkname = item.type, item.mode, item.size, item.linkname
                    target.addfile(info, source.extractfile(item) if item.isfile() else None)
    tar = buffer.getvalue()
    (out / NAME).write_bytes(gzip.compress(tar, mtime=0))
    return hashlib.sha256(tar).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    out = parser.parse_args().out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out, ignore_cleanup_errors=True) as temporary:
        ffmpeg, electron = Path(temporary) / "ffmpeg", Path(temporary) / "electron"
        fetch(ffmpeg, FFMPEG_REPOSITORY, FFMPEG_COMMIT)
        fetch(electron, ELECTRON_REPOSITORY, ELECTRON_COMMIT)
        trees = (("ffmpeg", git(ffmpeg, "archive", "--format=tar", FFMPEG_COMMIT)),
                 ("electron", git(electron, "archive", "--format=tar", ELECTRON_COMMIT, "--", *ELECTRON_PATHS)))
        print(out / NAME, bundle(trees, out))


if __name__ == "__main__":
    main()
