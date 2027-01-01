#!/usr/bin/env python3
"""Fail when a built file still holds a Nimbus Roman advance-width array.

An array that rhwp also writes in another table stays in the build for that
table and is not counted; the output says how many those are.
"""
import argparse
from pathlib import Path
import re
import struct

NIMBUS = "font_metric_nimbus_roman.rs"
MINIMUM = 4
ARRAY = re.compile(r"\[\s*((?:\d+\s*,\s*)+\d*)\s*\]")


def is_distinctive_width_array(values):
    return len(values) >= MINIMUM and max(values) <= 0xFFFF and len(set(values)) > 1


def arrays(text):
    for match in ARRAY.finditer(re.sub(r"//[^\n]*", "", text)):
        values = tuple(int(part) for part in match[1].split(",") if part.strip())
        if is_distinctive_width_array(values):
            yield values


def nimbus_only(source):
    renderer = source / "src/renderer"
    nimbus = set(arrays((renderer / NIMBUS).read_text(encoding="utf-8")))
    others = set()
    for path in source.glob("src/**/*.rs"):
        if path.name != NIMBUS:
            others.update(arrays(path.read_text(encoding="utf-8")))
    return sorted(nimbus - others), len(nimbus & others)


def found(patterns, data):
    return sum(struct.pack(f"<{len(values)}H", *values) in data for values in patterns)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True, help="unmodified rhwp source tree")
    parser.add_argument("files", type=Path, nargs="+")
    args = parser.parse_args()
    patterns, shared = nimbus_only(args.source)
    if not patterns:
        raise SystemExit("No Nimbus array found in the source. Pass the unmodified tree.")
    print(f"checking {len(patterns)} arrays of {MINIMUM}+ widths ({shared} shared with other tables skipped)")
    total = 0
    for path in args.files:
        count = found(patterns, path.read_bytes())
        print(f"{path.name}: {count} Nimbus width arrays")
        total += count
    if total:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
