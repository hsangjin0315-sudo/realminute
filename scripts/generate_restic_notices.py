#!/usr/bin/env python3
import base64
import hashlib
import io
import re
import sys
import tarfile
import zipfile

if __package__:
    from scripts import build_desktop
    from scripts.generate_rhwp_crate_notices import EMAIL, LICENSE_NAME, fetch
else:
    import build_desktop
    from generate_rhwp_crate_notices import EMAIL, LICENSE_NAME, fetch

OUT = build_desktop.ROOT / "docs/restic-notices.md"
MODULE_URL = "https://proxy.golang.org/{path}/@v/{version}.zip"
NOT_A_NOTICE = (".go", ".s", ".json", ".yml", ".yaml", ".png", ".sh", ".py", ".csv")
GO_SOURCE_SHA256 = {"go1.27.4": "73cfb8571aec0c01177687db87163d46aa20e9779672772891aa17654d9a6099"}
SUFFIX_LIST_URL = "https://raw.githubusercontent.com/publicsuffix/list/{revision}/public_suffix_list.dat"
DATA_LICENSES = (
    (b"/unicode/norm/tables17.0.0.go",
     "Unicode 17.0.0 and CLDR data in the tables of Go, golang.org/x/net/idna and golang.org/x/text",
     "https://raw.githubusercontent.com/unicode-org/cldr/release-48/LICENSE"),
    (b"/blackfriday/v2@v2.1.0/entities.go",
     "HTML character reference names in github.com/russross/blackfriday/v2 and the Go html package",
     "https://raw.githubusercontent.com/whatwg/html/2a1c38ff159196f3039b6578c56355bd6ed11400/LICENSE"),
)
GRANT = re.compile(r"Redistribution and use|Permission is hereby granted|Permission to use, copy|licensed under the MIT")
COMMENT = re.compile(r"/\*.*?\*/|(?:^[ \t]*//[^\n]*(?:\n|$))+", re.DOTALL | re.MULTILINE)


def go_version_and_modules(program):
    start = program.index(b"\xff Go buildinf:")
    if not program[start + 15] & 2:
        raise ValueError("build info is not stored inline")
    position = start + 32

    def string():
        nonlocal position
        length = shift = 0
        while True:
            byte = program[position]
            position += 1
            length |= (byte & 127) << shift
            shift += 7
            if byte < 128:
                break
        position += length
        return program[position - length:position]

    go_version = string().decode()
    rows = [line.split("\t") for line in string()[16:-16].decode().splitlines()]
    if any(row[0] == "=>" for row in rows):
        raise ValueError("replaced module: its notices need a separate check")
    return go_version, [row[1:4] for row in rows if row[0] == "dep"]


def go_sum_hash(archive):
    listing = "".join(f"{hashlib.sha256(archive.read(name)).hexdigest()}  {name}\n"
                      for name in sorted(archive.namelist()))
    return "h1:" + base64.b64encode(hashlib.sha256(listing.encode()).digest()).decode()


def escape(module_path):
    return re.sub("[A-Z]", lambda match: "!" + match[0].lower(), module_path)


def linked_folders(program):
    paths = re.findall(rb"/(?:pkg/mod|go/src)/([\w!@.+/-]+)/[\w.-]+?\.(?:go|s)", program)
    return {path.decode() for path in paths}


def header_licenses(files, linked):
    for name, data in files:
        if not name.endswith((".go", ".s")) or name.endswith("_test.go") or name.rpartition("/")[0] not in linked:
            continue
        for comment in COMMENT.findall(data.decode("utf-8", "replace")):
            text = re.sub(r"^[ \t]*(?://|/\*+| \*(?!/))[ \t]?|\*/", "", comment, flags=re.MULTILINE).strip()
            if GRANT.search(" ".join(text.split())):
                yield name, text


def suffix_list_notice(table):
    revision = re.search(rb"public_suffix_list\.dat, git revision ([0-9a-f]{40})", table)
    if not revision:
        raise ValueError("Public Suffix List: no source revision in table.go")
    url = SUFFIX_LIST_URL.format(revision=revision[1].decode())
    if b"Mozilla Public\n// License, v. 2.0" not in fetch(url):
        raise ValueError(f"Public Suffix List: no MPL-2.0 header in {url}")
    return f"- MPL-2.0: Public Suffix List, converted into data in golang.org/x/net/publicsuffix. Source: {url}"


def add(texts, data, user):
    text = EMAIL.sub("", data.decode("utf-8", "replace").replace("\r\n", "\n")).strip("\n")
    texts.setdefault(" ".join(text.split()), (text, []))[1].append(user)


def main():
    url, sha256 = build_desktop.INPUTS["restic.zip"]
    release = fetch(url)
    if hashlib.sha256(release).hexdigest() != sha256:
        raise ValueError("restic.zip")
    with zipfile.ZipFile(io.BytesIO(release)) as archive:
        program = archive.read(build_desktop.RESTIC_MEMBER)
    go_version, modules = go_version_and_modules(program)
    linked = linked_folders(program)
    texts, weak_copyleft = {}, []
    add(texts, fetch(f"https://raw.githubusercontent.com/restic/restic/v{build_desktop.RESTIC_VERSION}/LICENSE"),
        f"restic {build_desktop.RESTIC_VERSION} (LICENSE)")
    for name in ("LICENSE", "PATENTS"):
        add(texts, fetch(f"https://raw.githubusercontent.com/golang/go/{go_version}/{name}"),
            f"Go runtime and standard library {go_version} ({name})")
    for path, version, expected in modules:
        print(path, version, file=sys.stderr)
        escaped = escape(path)
        with zipfile.ZipFile(io.BytesIO(fetch(MODULE_URL.format(path=escaped, version=version)))) as module:
            if go_sum_hash(module) != expected:
                raise ValueError(f"{path} {version}: module zip does not match the binary")
            prefix = f"{path}@{version}/"
            found = [name for name in sorted(module.namelist())
                     if LICENSE_NAME.search(name.rsplit("/", 1)[-1]) or name.rsplit("/", 1)[-1] == "PATENTS"]
            found = [name for name in found if not name.lower().endswith(NOT_A_NOTICE) and "/testdata/" not in name]
            if not any("/" not in name.removeprefix(prefix) for name in found):
                raise ValueError(f"{path} {version}: no license file at the module root")
            if any(b"Mozilla Public License" in module.read(name) for name in found):
                weak_copyleft.append(f"- MPL-2.0: {path} {version}, unmodified. Source: "
                                     + MODULE_URL.format(path=escaped, version=version))
            if path == "golang.org/x/net":
                weak_copyleft.append(suffix_list_notice(module.read(prefix + "publicsuffix/table.go")))
            for name in found:
                add(texts, module.read(name), f"{path} {version} ({name.removeprefix(prefix)})")
            sources = ((escape(path) + name[len(path):], module.read(name)) for name in sorted(module.namelist()))
            for name, text in header_licenses(sources, linked):
                add(texts, text.encode(), f"{path} {version} ({name.partition('@')[2].partition('/')[2]}, header)")
    if not any("Public Suffix List" in row for row in weak_copyleft):
        raise ValueError("Public Suffix List: golang.org/x/net is not in the binary")
    for marker, user, license_url in DATA_LICENSES:
        if marker not in program:
            raise ValueError(f"{user}: not in the binary")
        add(texts, fetch(license_url), f"{user} ({license_url})")
    source = fetch(f"https://go.dev/dl/{go_version}.src.tar.gz")
    if hashlib.sha256(source).hexdigest() != GO_SOURCE_SHA256[go_version]:
        raise ValueError(go_version)
    with tarfile.open(fileobj=io.BytesIO(source)) as archive:
        sources = ((item.name.removeprefix("go/src/"), archive.extractfile(item).read()) for item in archive
                   if item.isfile() and item.name.startswith("go/src/"))
        for name, text in header_licenses(sources, linked):
            add(texts, text.encode(), f"Go {go_version} standard library ({name}, header)")
    lines = [
        f"# restic {build_desktop.RESTIC_VERSION} third-party notices",
        "",
        "Generated by `scripts/generate_restic_notices.py`; do not edit.",
        "",
        f"- Release: {url}",
        f"- SHA-256: `{sha256}`",
        f"- Built with {go_version}. The {len(modules)} modules below are the ones recorded in the",
        "  binary, and each license text comes from a module zip matching the recorded hash,",
        "  including licenses written only in the headers of linked source files.",
        "  Data compiled in under its own license is listed with that license's source.",
        "  Email addresses are removed.",
        *weak_copyleft,
        "",
        "```text",
        *(f"{path} {version}" for path, version, _ in modules),
    ]
    for text, users in texts.values():
        lines += ["", "-" * 80, *users, "-" * 80, text]
    lines += ["```", ""]
    OUT.write_text("\n".join(line.rstrip() for line in "\n".join(lines).split("\n")), encoding="utf-8")
    print(f"{OUT.relative_to(build_desktop.ROOT)}: {len(modules)} modules")


if __name__ == "__main__":
    main()
