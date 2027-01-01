import argparse
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
IGNORED_SUFFIXES = (".js", ".mjs", ".cjs", ".ts", ".map", ".css", ".json", ".svg", ".pdf")
LICENSE_PREFIXES = ("LICENSE", "LICENCE", "COPYING", "OFL")
NOTICE_WORDS = ("LICENSE", "LICENCE", "COPYING", "NOTICE")
LICENSE_NAMED_FILE = re.compile(r"(^|[-_.])(OFL|IJG|LPPL)([-_.]|$)|^UNICODE-\d", re.IGNORECASE)
SHIPPED_DEV_PACKAGES = ("node_modules/tailwindcss",)
RHWP_PACKAGE = "@rhwp/core"


def load_fallback_licenses(doc_path):
    text = doc_path.read_text(encoding="utf-8")
    pattern = re.compile(
        r"^####\s+`([^`]+)`\s+(\S+)\s+\([^)]+\)\s*\n(.*?)```text\n(.*?)\n```",
        re.MULTILINE | re.DOTALL,
    )
    fallbacks = {}
    for name, version, meta, body in pattern.findall(text):
        source = ""
        for line in meta.splitlines():
            if line.strip().startswith("- 출처:"):
                source = line.strip().removeprefix("- 출처:").strip()
                break
        fallbacks[(name, version)] = (source or doc_path.name, body.strip())
    return fallbacks


def find_license_files(folder):
    return sorted(
        p for p in folder.rglob("*")
        if p.is_file()
        and "node_modules" not in p.relative_to(folder).parts
        and p.suffix.lower() not in IGNORED_SUFFIXES
        and (any(w in p.name.upper() for w in NOTICE_WORDS) or LICENSE_NAMED_FILE.search(p.name))
    )


def has_primary_license(paths):
    return any(p.name.upper().startswith(LICENSE_PREFIXES) for p in paths)


def load_crate_notices(path, version):
    """The @rhwp/core npm package does not ship the license texts of its crates.io dependencies."""
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    if not text.startswith(f"# {RHWP_PACKAGE} {version} Rust crate notices\n"):
        raise ValueError(
            f"No Rust crate notices for {RHWP_PACKAGE} {version}: "
            "update and run scripts/generate_rhwp_crate_notices.py"
        )
    return text.strip()


def generate_web_notices(web_root, doc_path=None, crate_doc_path=None):
    web_root = Path(web_root)
    doc_path = Path(doc_path) if doc_path is not None else ROOT / "docs/third-party-notices.md"
    packages = json.loads((web_root / "package-lock.json").read_text(encoding="utf-8"))["packages"]
    crate_doc_path = Path(crate_doc_path or ROOT / "docs/rhwp-crate-notices.md")
    fallbacks = load_fallback_licenses(doc_path) if doc_path.is_file() else {}
    lines = []
    missing_install = []
    missing_license = []

    for key, meta in sorted(packages.items()):
        if not key or (meta.get("dev") and key not in SHIPPED_DEV_PACKAGES):
            continue
        name = key.split("node_modules/")[-1]
        version = meta.get("version") or ""
        license_id = meta.get("license", "(not recorded)")
        folder = web_root / key
        if not folder.is_dir():
            missing_install.append(f"{name} {version}")
            continue
        texts = find_license_files(folder)
        lines.append("=" * 80)
        lines.append(f"{name} {version} {license_id}")
        for text in texts:
            lines.append("-" * 80)
            lines.append(text.relative_to(folder).as_posix())
            lines.append(text.read_text(encoding="utf-8", errors="replace").strip())
        if not has_primary_license(texts):
            fallback = fallbacks.get((name, version))
            if fallback is None:
                missing_license.append(f"{name} {version} ({license_id})")
            else:
                source, body = fallback
                lines.append("-" * 80)
                lines.append(f"LICENSE (upstream: {source})")
                lines.append(body)
        if name == RHWP_PACKAGE:
            lines.append("-" * 80)
            lines.append(load_crate_notices(crate_doc_path, version))

    errors = []
    if missing_install:
        errors.append("Missing installed packages:\n  " + "\n  ".join(missing_install))
    if missing_license:
        errors.append("No license text found:\n  " + "\n  ".join(missing_license))
    if errors:
        raise ValueError("\n".join(errors))
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("web_root", type=Path, nargs="?", default=ROOT / "apps/web")
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--fallback-doc", type=Path, default=ROOT / "docs/third-party-notices.md")
    args = parser.parse_args()
    try:
        output = generate_web_notices(args.web_root, args.fallback_doc)
    except ValueError as error:
        print(error, file=sys.stderr)
        raise SystemExit(1) from None
    if args.out is not None:
        args.out.write_text(output, encoding="utf-8")
    else:
        sys.stdout.write(output)


if __name__ == "__main__":
    main()
