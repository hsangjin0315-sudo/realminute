#!/usr/bin/env python3
"""Helper checks for scripts/leak-guard.sh. Standard library only.

  leak_check.py fingerprint --fingerprints FILE [--allow FILE] PATH...
      Look for text copied from private source material (real transcripts, minutes, glossaries).
      FILE is a fingerprint set made by `build`: hashes of normalised text windows, never the text.
      Prints `path:line: N matching windows` for each hit, never the text itself. The optional
      allow file holds reviewed false positives (blocks of text separated by `%%` lines).
  leak_check.py manifest --manifest FILE --tree DIR
      Every data file under DIR (laid out with repository-relative paths) must be listed in the
      data manifest with the same SHA-256. Data files are everything under demo/, eval/, templates/
      and any fixtures/ folder, plus data-shaped files (JSON, CSV, subtitles, text, media, images,
      office documents) anywhere else except well-known config files.
  leak_check.py manifest-update [--root DIR]
      Rewrite data-manifest.txt from the data files git tracks. Maintainers run this after
      reviewing new dummy data; agents do not.
  leak_check.py build --out FILE [--window N] [--max-docs D]
      Read JSON lines {"text": "..."} on stdin, one private document per line, and write a
      fingerprint set. Windows that appear in D or more documents are dropped as boilerplate.

Exit codes: 0 clean, 1 findings, 2 usage or input error. leak-guard.sh treats 2 as a block.
"""
from __future__ import annotations

import argparse
import array
import bisect
import codecs
import hashlib
import json
import os
import re
import struct
import subprocess
import sys
import unicodedata
from pathlib import Path

MAGIC = b"RMFP1\0"
HEADER = struct.Struct("<6sHQ")  # magic, window, count
DEFAULT_WINDOW = 24

DATA_DIRS = ("demo/", "eval/", "templates/", "fixtures/")
DATA_EXTS = {
    ".json", ".jsonl", ".ndjson", ".csv", ".tsv", ".srt", ".vtt", ".txt",
    ".wav", ".mp3", ".m4a", ".webm", ".ogg", ".flac", ".mp4", ".mov",
    ".hwp", ".hwpx", ".docx", ".xlsx", ".pptx", ".pdf",
    # Images cannot be read by the text checks; a screenshot of real minutes would pass them.
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp", ".tif", ".tiff", ".heic", ".ico",
}
CONFIG_NAMES = {"package.json", "package-lock.json", "jsconfig.json", "components.json", "data-manifest.txt"}
CONFIG_PATTERNS = (re.compile(r"tsconfig.*\.json$"), re.compile(r".*\.config\.json$"), re.compile(r"\..*rc\.json$"),
                   re.compile(r"requirements.*\.txt$"), re.compile(r"license.*", re.I))
MANIFEST = "data-manifest.txt"


# ---------------------------------------------------------------- fingerprints

def normalise(text: str) -> tuple[str, list[int]]:
    """Letters and digits only, lower-cased, with the 1-based line number of each kept character."""
    chars: list[str] = []
    lines: list[int] = []
    line = 1
    for ch in unicodedata.normalize("NFKC", text):
        if ch == "\n":
            line += 1
        elif ch.isalnum():
            chars.append(ch.lower())
            lines.append(line)
    return "".join(chars), lines


def _hash(window: str) -> int:
    return int.from_bytes(hashlib.blake2b(window.encode("utf-8"), digest_size=8).digest(), "little")


def _window_ok(window: str) -> bool:
    # Mostly-digit windows (dates, ids, timestamps) collide across unrelated text.
    return sum(1 for c in window if not c.isdigit()) * 2 >= len(window)


def window_hashes(norm: str, window: int):
    for i in range(len(norm) - window + 1):
        w = norm[i:i + window]
        if _window_ok(w):
            yield i, _hash(w)


def load_fingerprints(path: Path) -> tuple[int, array.array]:
    with open(path, "rb") as fh:
        head = fh.read(HEADER.size)
        if len(head) != HEADER.size:
            raise ValueError("fingerprint file is truncated")
        magic, window, count = HEADER.unpack(head)
        if magic != MAGIC or window < 8:
            raise ValueError("not a RealMinute fingerprint file")
        arr = array.array("Q")
        arr.fromfile(fh, count)
    if sys.byteorder != "little":
        arr.byteswap()
    return window, arr


def _contains(arr: array.array, h: int) -> bool:
    i = bisect.bisect_left(arr, h)
    return i < len(arr) and arr[i] == h


_BOMS = (
    (codecs.BOM_UTF32_LE, "utf-32"),
    (codecs.BOM_UTF32_BE, "utf-32"),
    (codecs.BOM_UTF16_LE, "utf-16"),
    (codecs.BOM_UTF16_BE, "utf-16"),
)


def decode_wide(data: bytes) -> str | None:
    for bom, codec in _BOMS:
        if data.startswith(bom):
            return data.decode(codec, "replace")
    head = data[:4096]
    if len(head) >= 4 and b"\0" in head:
        for parity, codec in ((1, "utf-16-le"), (0, "utf-16-be")):
            side = head[parity::2]
            if side.count(0) * 2 >= len(side) and head[1 - parity::2].count(0) == 0:
                return data.decode(codec, "replace")
    return None


def _read_text(path: Path) -> str | None:
    try:
        data = path.read_bytes()
    except OSError:
        return None
    wide = decode_wide(data)
    if wide is not None:
        return wide
    if b"\0" in data[:4096]:
        return None  # binary
    return data.decode("utf-8", "replace")


def _iter_files(paths: list[str]):
    for p in paths:
        root = Path(p)
        if root.is_file():
            yield root
        elif root.is_dir():
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if d != ".git"]
                for name in sorted(filenames):
                    yield Path(dirpath) / name


def cmd_fingerprint(args) -> int:
    try:
        window, arr = load_fingerprints(Path(args.fingerprints))
    except (OSError, ValueError) as exc:
        print(f"cannot read fingerprints: {exc}", file=sys.stderr)
        return 2
    allowed: set[int] = set()
    if args.allow and Path(args.allow).is_file():
        # Reviewed false positives: blocks of text separated by `%%` lines; `#` lines are comments.
        lines = [ln for ln in Path(args.allow).read_text(encoding="utf-8").splitlines() if not ln.startswith("#")]
        for block in "\n".join(lines).split("\n%%\n"):
            allowed.update(h for _, h in window_hashes(normalise(block)[0], window))
    found = 0
    for path in _iter_files(args.paths):
        text = _read_text(path)
        if text is None:
            continue
        norm, lines = normalise(text)
        per_line: dict[int, int] = {}
        for i, h in window_hashes(norm, window):
            if h not in allowed and _contains(arr, h):
                per_line[lines[i]] = per_line.get(lines[i], 0) + 1
        for line, n in sorted(per_line.items()):
            print(f"{path}:{line}: {n} matching window{'s' if n > 1 else ''}")
            found += 1
    return 1 if found else 0


def cmd_build(args) -> int:
    window = args.window
    per_doc: list[int] = []
    docs = 0
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            text = json.loads(raw)["text"]
        except (ValueError, KeyError, TypeError):
            print("build: each input line must be a JSON object with a text field", file=sys.stderr)
            return 2
        hashes = {h for _, h in window_hashes(normalise(text)[0], window)}
        per_doc.extend(hashes)
        docs += 1
    per_doc.sort()
    keep = array.array("Q")
    dropped = 0
    i = 0
    while i < len(per_doc):
        j = i
        while j < len(per_doc) and per_doc[j] == per_doc[i]:
            j += 1
        if j - i < args.max_docs:
            keep.append(per_doc[i])
        else:
            dropped += 1
        i = j
    if sys.byteorder != "little":
        keep.byteswap()
    out = Path(args.out)
    tmp = out.with_name(out.name + ".tmp")
    with open(tmp, "wb") as fh:
        fh.write(HEADER.pack(MAGIC, window, len(keep)))
        keep.tofile(fh)
    os.replace(tmp, out)
    print(json.dumps({"documents": docs, "windows": len(keep), "boilerplate_dropped": dropped, "window": window}))
    return 0


# ---------------------------------------------------------------- data manifest

def is_data(rel: str) -> bool:
    rel = rel.replace(os.sep, "/")
    if rel.startswith(DATA_DIRS) or "/fixtures/" in rel:
        return True
    if rel.startswith(".github/"):
        return False
    name = rel.rsplit("/", 1)[-1]
    if name.lower() in CONFIG_NAMES or any(p.match(name) for p in CONFIG_PATTERNS):
        return False
    return os.path.splitext(name)[1].lower() in DATA_EXTS


def is_data_file(root: Path, rel: str) -> bool:
    if is_data(rel):
        return True
    try:
        with open(root / rel, "rb") as fh:
            return decode_wide(fh.read(4096)) is not None
    except OSError:
        return False


def cmd_decode(args) -> int:
    src, out = Path(args.src), Path(args.out)
    for path in _iter_files([str(src)]):
        try:
            wide = decode_wide(path.read_bytes())
        except OSError:
            continue
        if wide is None:
            continue
        dest = out / (path.relative_to(src).as_posix() + ".txt")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(wide, encoding="utf-8")
    return 0


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 16), b""):
            h.update(block)
    return h.hexdigest()


def read_manifest(path: Path | None) -> dict[str, str]:
    entries: dict[str, str] = {}
    if path is None or not path.is_file():
        return entries
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        digest, _, rel = line.partition("  ")
        entries[rel] = digest
    return entries


def cmd_manifest(args) -> int:
    tree = Path(args.tree)
    if not tree.is_dir():
        print(f"manifest: no such tree {tree}", file=sys.stderr)
        return 2
    entries = read_manifest(Path(args.manifest) if args.manifest else None)
    found = 0
    for path in _iter_files([str(tree)]):
        rel = path.relative_to(tree).as_posix()
        if not is_data_file(tree, rel):
            continue
        want = entries.get(rel)
        if want is None:
            print(f"{rel}: data file not in {MANIFEST}")
            found += 1
        elif want != sha256(path):
            print(f"{rel}: data file differs from {MANIFEST}")
            found += 1
    return 1 if found else 0


def cmd_manifest_update(args) -> int:
    root = Path(args.root).resolve()
    listed = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], capture_output=True, check=True).stdout
    rels = sorted(r for r in listed.decode("utf-8").split("\0") if r and (root / r).is_file() and is_data_file(root, r))
    lines = [
        "# RealMinute data manifest: the only data files this repository may contain.",
        "# Data = everything under demo/, eval/, templates/ and fixtures/ folders, plus data-shaped files",
        "# (JSON, CSV, subtitles, text, media, office documents) anywhere else. All of it is invented dummy",
        "# data. Commits that add or change a data file not listed here with the same SHA-256 are blocked.",
        "# Regenerate with `python3 scripts/leak_check.py manifest-update` only after a maintainer has",
        "# reviewed the new data.",
    ]
    lines += [f"{sha256(root / r)}  {r}" for r in rels]
    (root / MANIFEST).write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"{MANIFEST}: {len(rels)} data files")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="leak_check.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("fingerprint")
    p.add_argument("--fingerprints", required=True)
    p.add_argument("--allow")
    p.add_argument("paths", nargs="+")
    p = sub.add_parser("manifest")
    p.add_argument("--manifest")
    p.add_argument("--tree", required=True)
    p = sub.add_parser("decode")
    p.add_argument("--src", required=True)
    p.add_argument("--out", required=True)
    p = sub.add_parser("manifest-update")
    p.add_argument("--root", default=".")
    p = sub.add_parser("build")
    p.add_argument("--out", required=True)
    p.add_argument("--window", type=int, default=DEFAULT_WINDOW)
    p.add_argument("--max-docs", type=int, default=3)
    args = ap.parse_args(argv)
    return {"fingerprint": cmd_fingerprint, "manifest": cmd_manifest,
            "manifest-update": cmd_manifest_update, "decode": cmd_decode, "build": cmd_build}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
