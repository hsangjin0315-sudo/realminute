#!/usr/bin/env python3
import hashlib
import io
from pathlib import Path
import posixpath
import re
import tarfile
import tomllib
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
VERSION = "0.9.3"
SOURCE = f"https://raw.githubusercontent.com/edwardkim/rhwp/v{VERSION}"
CRATE_URL = "https://static.crates.io/crates/{name}/{name}-{version}.crate"
OUT = ROOT / "docs/rhwp-crate-notices.md"
# Crates whose crates.io package has no license file: the text in their repository.
UPSTREAM_LICENSES = {
    ("alloc-stdlib", "0.3.0"): "dropbox/rust-alloc-no-stdlib/0a81fd6928ea3b33c8cd484aa4575d50ffb98012/LICENSE",
    ("taffy", "0.14.0"): "DioxusLabs/taffy/v0.14.0/LICENSE",
}
TARGET = {
    "target_arch": {"wasm32"}, "target_os": {"unknown"}, "target_family": {"wasm"},
    "target_env": {""}, "target_vendor": {"unknown"}, "target_pointer_width": {"32"},
    "target_endian": {"little"}, "target_has_atomic": {"8", "16", "32", "ptr"},
}
LICENSE_NAME = re.compile(r"LICEN[CS]E|COPYING|COPYRIGHT|NOTICE|UNLICENSE", re.IGNORECASE)
SOURCE_SUFFIXES = (".rs", ".toml", ".json", ".py", ".sh", ".yml", ".png", ".pdf")
EMAIL = re.compile(r"\s*<?\b[\w.+-]+@[\w-]+(\.[\w-]+)+\b>?")


def fetch(url):
    request = urllib.request.Request(url, headers={"User-Agent": "license-notice-generator"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read()


def target_key_matches_wasm32(expression):
    if not expression.startswith("cfg("):
        return expression == "wasm32-unknown-unknown"
    tokens = re.findall(r'"[^"]*"|\w+|[(),=]', expression[3:])

    def parse(index):
        word = tokens[index]
        following = tokens[index + 1] if index + 1 < len(tokens) else ""
        if following == "(":
            index += 2
            values = []
            while tokens[index] != ")":
                if tokens[index] == ",":
                    index += 1
                    continue
                value, index = parse(index)
                values.append(value)
            if word == "not":
                return not values[0], index + 1
            return (all if word == "all" else any)(values), index + 1
        if following == "=":
            return tokens[index + 2].strip('"') in TARGET.get(word, ()), index + 3
        return False, index + 1

    index = 1
    return parse(index)[0]


def caret_or_exact_match(version, requirement):
    wanted = requirement.split(",")[0].strip()
    exact = wanted.startswith("=")
    wanted = wanted.lstrip("=^~>< ")
    if exact:
        return version == wanted
    have = version.split("+")[0].split("-")[0].split(".")
    need = wanted.split("+")[0].split("-")[0].split(".")
    for position, part in enumerate(need):
        if part == "*":
            return True
        if int(part) != 0 or position == len(need) - 1:
            return have[: position + 1] == need[: position + 1]
    return True


class Crate:
    def __init__(self, manifest, files):
        self.manifest = manifest
        self.files = files
        self.features = set()
        self.weak = {}
        self.enabled = {}

    def declared(self):
        tables = [self.manifest.get("dependencies", {})]
        for key, table in self.manifest.get("target", {}).items():
            if target_key_matches_wasm32(key):
                tables.append(table.get("dependencies", {}))
        found = {}
        for table in tables:
            for alias, spec in table.items():
                spec = {"version": spec} if isinstance(spec, str) else dict(spec)
                if spec.pop("workspace", False):
                    raise ValueError(f"workspace dependency is not supported: {alias}")
                found.setdefault(alias, []).append(spec)
        return found


def load_crate(package, path):
    name, version = package["name"], package["version"]
    if "source" not in package:
        manifest = tomllib.loads(fetch(f"{SOURCE}/{path}/Cargo.toml").decode("utf-8"))
        return Crate(manifest, None)
    data = fetch(CRATE_URL.format(name=name, version=version))
    if hashlib.sha256(data).hexdigest() != package["checksum"]:
        raise ValueError(f"checksum mismatch: {name} {version}")
    prefix = f"{name}-{version}/"
    files = {}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        for member in archive.getmembers():
            relative = member.name.removeprefix(prefix)
            base = posixpath.basename(relative)
            if not member.isfile():
                continue
            if relative == "Cargo.toml" or (
                LICENSE_NAME.search(base) and not base.lower().endswith(SOURCE_SUFFIXES)
            ):
                files[relative] = archive.extractfile(member).read().decode("utf-8", "replace")
    return Crate(tomllib.loads(files.pop("Cargo.toml")), files)


def resolve_wasm32_default_dependencies(lock, root_manifest):
    packages = {(p["name"], p["version"]): p for p in lock}
    paths = {}
    crates = {}
    root_key = (root_manifest["package"]["name"], root_manifest["package"]["version"])
    crates[root_key] = Crate(root_manifest, None)
    queue = [(root_key, {"default"})]

    def locked(key, spec, alias):
        wanted = spec.get("package", alias)
        matches = []
        for entry in packages[key].get("dependencies", []):
            parts = entry.split()
            if parts[0] != wanted:
                continue
            versions = [parts[1]] if len(parts) > 1 else [v for n, v in packages if n == wanted]
            matches += [v for v in versions if caret_or_exact_match(v, spec.get("version", "*"))]
        return (wanted, max(matches)) if matches else None

    while queue:
        key, requested = queue.pop()
        crate = crates[key]
        declared = crate.declared()
        table = crate.manifest.get("features", {})
        explicit = {v[4:] for values in table.values() for v in values if v.startswith("dep:")}
        pending = list(requested - crate.features)
        wanted = {}
        while pending:
            feature = pending.pop()
            if feature.startswith("dep:"):
                wanted.setdefault(feature[4:], set())
            elif "?/" in feature:
                alias, sub = feature.split("?/")
                crate.weak.setdefault(alias, set()).add(sub)
            elif "/" in feature:
                alias, sub = feature.split("/")
                wanted.setdefault(alias, set()).add(sub)
                if alias in table and alias != feature:
                    pending.append(alias)
            elif feature not in crate.features:
                crate.features.add(feature)
                if feature in table:
                    pending.extend(table[feature])
                elif feature in declared and feature not in explicit:
                    wanted.setdefault(feature, set())
        for alias, specs in declared.items():
            if not all(spec.get("optional") for spec in specs):
                wanted.setdefault(alias, set())
        for alias in set(wanted) | set(crate.enabled):
            for spec in declared.get(alias, []):
                child = locked(key, spec, alias)
                if child is None:
                    continue
                features = set(spec.get("features", []))
                features |= wanted.get(alias, set()) | crate.weak.get(alias, set())
                if spec.get("default-features", spec.get("default_features", True)):
                    features.add("default")
                if "path" in spec:
                    paths[child] = posixpath.normpath(posixpath.join(paths.get(key, ""), spec["path"]))
                first = child not in crates
                if first:
                    crates[child] = load_crate(packages[child], paths.get(child))
                crate.enabled[alias] = True
                if first or features - crates[child].features:
                    queue.append((child, features))
    del crates[root_key]
    return crates


def render(crates, lock_digest):
    listed = []
    texts = {}
    for (name, version), crate in sorted(crates.items()):
        if crate.files is None:
            continue
        package = crate.manifest.get("package", {})
        license_id = package.get("license") or f"see {package.get('license-file', '?')}"
        listed.append(f"{name} {version} ({license_id})")
        files = dict(crate.files)
        if not files:
            upstream = UPSTREAM_LICENSES.get((name, version))
            if upstream is None:
                raise ValueError(f"no license file: {name} {version} ({license_id})")
            url = f"https://raw.githubusercontent.com/{upstream}"
            files[f"from {url}"] = fetch(url).decode("utf-8")
        for path, text in sorted(files.items()):
            text = EMAIL.sub("", text).replace("\r\n", "\n").strip()
            whitespace_normalized = " ".join(text.split())
            texts.setdefault(whitespace_normalized, (text, []))[1].append(f"{name} {version}: {path}")
    lines = [
        f"# @rhwp/core {VERSION} Rust crate notices",
        "",
        f"Generated by `scripts/generate_rhwp_crate_notices.py`; do not edit. Source: the",
        f"`Cargo.lock` of rhwp tag `v{VERSION}` (SHA-256 `{lock_digest}`), normal",
        "dependencies for `wasm32-unknown-unknown` with default features. The list is",
        "worked out from the manifests, not read from the built WASM, so it also names",
        "compile-time crates such as procedural macros. License texts are copied from the",
        "crate files on crates.io, or the crate repository when the file is missing, with",
        "email addresses removed. Crates vendored inside the",
        "rhwp repository ship their notices in the npm package under `notices/vendor/`.",
        "",
        "```text",
        f"Crates ({len(listed)}):",
        *listed,
    ]
    for text, users in texts.values():
        lines += ["", "-" * 80, *users, "-" * 80, text]
    lines += ["```", ""]
    return "\n".join(line.rstrip() for line in "\n".join(lines).split("\n"))


def main():
    lock_data = fetch(f"{SOURCE}/Cargo.lock")
    manifest = tomllib.loads(fetch(f"{SOURCE}/Cargo.toml").decode("utf-8"))
    crates = resolve_wasm32_default_dependencies(tomllib.loads(lock_data.decode("utf-8"))["package"], manifest)
    text = render(crates, hashlib.sha256(lock_data).hexdigest())
    OUT.write_text(text, encoding="utf-8")
    print(f"{OUT.relative_to(ROOT)}: {len(crates)} crates including vendored ones")


if __name__ == "__main__":
    main()
