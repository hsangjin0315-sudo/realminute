import json
from pathlib import Path
import re

import pytest

from scripts.generate_web_notices import generate_web_notices, load_fallback_licenses

ROOT = Path(__file__).resolve().parents[1]


def _write_lock(web_root, packages):
    web_root.mkdir(parents=True, exist_ok=True)
    (web_root / "package-lock.json").write_text(
        json.dumps({"packages": {"": {}, **packages}}), encoding="utf-8"
    )


def test_missing_installed_package_fails(tmp_path):
    _write_lock(tmp_path, {"node_modules/example-pkg": {"version": "1.0.0", "license": "MIT"}})
    with pytest.raises(ValueError, match=r"(?s)Missing installed packages:.*example-pkg 1\.0\.0"):
        generate_web_notices(tmp_path, doc_path=tmp_path / "none.md")


def test_missing_license_text_fails(tmp_path):
    _write_lock(tmp_path, {"node_modules/example-pkg": {"version": "1.0.0", "license": "MIT"}})
    pkg = tmp_path / "node_modules/example-pkg"
    pkg.mkdir(parents=True)
    (pkg / "index.js").write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match=r"(?s)No license text found:.*example-pkg 1\.0\.0"):
        generate_web_notices(tmp_path, doc_path=tmp_path / "none.md")


def test_fallback_license_doc_covers_four_packages(tmp_path):
    doc = ROOT / "docs/third-party-notices.md"
    fallbacks = load_fallback_licenses(doc)
    expected = {
        ("@astryxdesign/core", "0.7.17"),
        ("@astryxdesign/theme-neutral", "0.7.17"),
        ("@stylexjs/stylex", "0.19.2"),
        ("react-remove-scroll-bar", "2.3.8"),
    }
    assert expected.issubset(fallbacks.keys())
    packages = {}
    for name, version in expected:
        packages[f"node_modules/{name}"] = {"version": version, "license": "MIT"}
        (tmp_path / "node_modules" / name).mkdir(parents=True)
    _write_lock(tmp_path, packages)
    output = generate_web_notices(tmp_path, doc_path=doc)
    for name, version in expected:
        assert f"{name} {version} MIT" in output
    assert "Meta Platforms, Inc." in output
    assert "Anton Korzunov" in output


def test_root_notice_lists_every_non_dev_web_package():
    lock = json.loads((ROOT / "apps/web/package-lock.json").read_text(encoding="utf-8"))["packages"]
    notice_text = (ROOT / "NOTICE").read_text(encoding="utf-8")
    notice_pkgs = {
        (m.group(1), m.group(2))
        for line in notice_text.splitlines()
        if (m := re.match(r"^\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|$", line))
        and m.group(1) != "Package"
    }
    lock_pkgs = {
        (key.split("node_modules/")[-1], meta["version"])
        for key, meta in lock.items()
        if key and not meta.get("dev")
    }
    assert lock_pkgs - notice_pkgs == set()


def _install(web_root, name, files):
    folder = web_root / "node_modules" / name
    for relative, text in files.items():
        (folder / relative).parent.mkdir(parents=True, exist_ok=True)
        (folder / relative).write_text(text, encoding="utf-8")


def test_collects_texts_named_after_their_license(tmp_path):
    _write_lock(tmp_path, {"node_modules/example-pkg": {"version": "1.0.0", "license": "MIT"}})
    wanted = ("LPPL-1.3c.txt", "Unicode-3.0.txt", "vendor/README.ijg", "fonts/Some-OFL.txt")
    files = {"LICENSE": "main text", **{name: f"text of {name}" for name in wanted}}
    _install(tmp_path, "example-pkg", {**files, "UnicodeData.txt": "table data"})
    output = generate_web_notices(tmp_path, doc_path=tmp_path / "none.md")
    for name in wanted:
        assert f"text of {name}" in output
    assert "table data" not in output


def test_includes_development_package_whose_css_is_shipped(tmp_path):
    _write_lock(tmp_path, {
        "node_modules/tailwindcss": {"version": "4.3.3", "license": "MIT", "dev": True},
        "node_modules/build-tool": {"version": "1.0.0", "license": "MIT", "dev": True},
    })
    _install(tmp_path, "tailwindcss", {"LICENSE": "Tailwind Labs text"})
    output = generate_web_notices(tmp_path, doc_path=tmp_path / "none.md")
    assert "Tailwind Labs text" in output
    assert "build-tool" not in output


def test_rhwp_crate_notices_must_match_installed_version(tmp_path):
    lock = json.loads((ROOT / "apps/web/package-lock.json").read_text(encoding="utf-8"))["packages"]
    version = lock["node_modules/@rhwp/core"]["version"]
    _write_lock(tmp_path, {"node_modules/@rhwp/core": {"version": version, "license": "MIT"}})
    _install(tmp_path, "@rhwp/core", {"LICENSE": "rhwp text"})
    output = generate_web_notices(tmp_path, doc_path=tmp_path / "none.md")
    assert "Crates (" in output
    _write_lock(tmp_path, {"node_modules/@rhwp/core": {"version": "0.0.0", "license": "MIT"}})
    with pytest.raises(ValueError, match="No Rust crate notices"):
        generate_web_notices(tmp_path, doc_path=tmp_path / "none.md")
