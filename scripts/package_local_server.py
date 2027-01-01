import argparse
import gzip
import hashlib
import importlib.util
import io
from pathlib import Path
import re
import subprocess
import tarfile

ROOT = Path(__file__).resolve().parents[1]
WEB = "apps/web/dist/"
ASSETS = (
    "meetings-app.js",
    "meetings-app.css",
    "meetings-app.wasm",
    "caption-processor.js",
    "LICENSE-Pretendard.md",
    "SOURCE_HASH",
)
NOTICES = ("NOTICE", "THIRD_PARTY_NOTICES-web.txt")


def _load_generate_web_notices():
    try:
        from scripts.generate_web_notices import generate_web_notices
        return generate_web_notices
    except ModuleNotFoundError:
        spec = importlib.util.spec_from_file_location(
            "generate_web_notices", Path(__file__).with_name("generate_web_notices.py")
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.generate_web_notices


def check_assets(files):
    for asset in ASSETS:
        if not files.get(WEB + asset):
            raise ValueError(f"Missing asset {asset}")
    fonts = re.findall(rb"meetings-font-[\w-]+\.woff2", files[WEB + "meetings-app.css"])
    if not fonts or not all(files.get(WEB + name.decode()) for name in fonts):
        raise ValueError("Missing web font")


def check_notices(files):
    for name in NOTICES:
        if not files.get(name):
            raise ValueError(f"Missing notice {name}")


def package(dist, destination, web_notices=None):
    sources = subprocess.check_output(["git", "ls-files", "server/src"], cwd=ROOT, text=True).splitlines()
    sources += subprocess.check_output(["git", "ls-files", ".agents/tools", "templates/hwpx"],
                                       cwd=ROOT, text=True).splitlines()
    sources += [
        "connect/src/realminute_connect/__init__.py",
        "connect/src/realminute_connect/adapter.py",
        "connect/src/realminute_connect/convert.py",
        "connect/src/realminute_connect/selected_folder.py",
        "connect/src/realminute_connect/semantic.py",
        "connect/src/realminute_connect/server.py",
        "connect/src/realminute_connect/spec.py",
        "connect/src/realminute_connect/textsearch.py",
        "connect/src/realminute_connect/adapters/__init__.py",
        "connect/src/realminute_connect/adapters/postgres.py",
        "connect/src/realminute_connect/adapters/markdown_folder.py",
    ]
    sources += ["scripts/local_server.py", "scripts/check_local_server.py", "docs/local-server.md",
                "server/src/realminute/media_process.py",
                ".agents/skills/meeting-minutes-pipeline/references/writing-guide.md",
                ".agents/skills/meeting-minutes-pipeline/references/meeting-master-schema.md",
                ".agents/skills/meeting-minutes-pipeline/references/review-checklist.md",
                "docs/third-party-notices.md", "docs/rhwp-crate-notices.md", "docs/restic-notices.md",
                "docs/connector-crate-notices.md",
                "apps/web/LICENSE-Pretendard.md", "LICENSE", "NOTICE"]
    paths = {name: ROOT / name for name in sources}
    generated_notices = None
    if web_notices is None:
        candidate = dist / "THIRD_PARTY_NOTICES-web.txt"
        fallback = ROOT / "THIRD_PARTY_NOTICES-web.txt"
        if candidate.exists():
            web_notices = candidate
        elif fallback.exists():
            web_notices = fallback
        else:
            generated_notices = _load_generate_web_notices()(ROOT / "apps/web").encode("utf-8")
    if web_notices is not None:
        paths["THIRD_PARTY_NOTICES-web.txt"] = web_notices
    paths.update({WEB + p.name: p for p in dist.iterdir()
                  if p.name in ASSETS or re.fullmatch(r"meetings-font-[\w-]+\.woff2", p.name)})
    files = {}
    for name, path in sorted(paths.items()):
        if path.is_symlink() or not path.is_file():
            raise ValueError(name)
        data = path.read_bytes()
        if re.search(rb"/Users/|BEGIN [A-Z ]*PRIVATE KEY|ghp_[a-zA-Z0-9]{36}|AIza[0-9a-zA-Z_-]{35}", data):
            raise ValueError(name)
        files[name] = data
    if generated_notices is not None:
        if re.search(rb"/Users/|BEGIN [A-Z ]*PRIVATE KEY|ghp_[a-zA-Z0-9]{36}|AIza[0-9a-zA-Z_-]{35}", generated_notices):
            raise ValueError("THIRD_PARTY_NOTICES-web.txt")
        files["THIRD_PARTY_NOTICES-web.txt"] = generated_notices
    check_assets(files)
    check_notices(files)
    buffer = io.BytesIO()
    with tarfile.open(mode="w", fileobj=buffer) as archive:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    blob = gzip.compress(buffer.getvalue(), mtime=0)
    digest = hashlib.sha256(blob).hexdigest()
    target = destination / f"realminute-local-{digest[:12]}.tar.gz"
    if not target.exists():
        with target.open("xb") as output:
            output.write(blob)
    if target.read_bytes() != blob:
        raise ValueError("Archive mismatch")
    with tarfile.open(target) as archive:
        actual = {item.name: archive.extractfile(item).read() for item in archive}
        check_assets(actual)
        check_notices(actual)
        if actual != files:
            raise ValueError("Archive contents differ")
    print(target.resolve(), digest)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--dist", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--web-notices", type=Path, default=None)
    args = parser.parse_args()
    package(args.dist, args.out, args.web_notices)
