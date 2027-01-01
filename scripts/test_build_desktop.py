import fnmatch
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import struct
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
import tarfile
from tempfile import TemporaryDirectory
from typing import NamedTuple
import zipfile
import zlib

import pytest

from scripts import build_desktop, electron_ffmpeg_source, generate_restic_notices
from scripts.package_local_server import package
from scripts.test_package_local_server import _write_dist


def _inputs(tmp_path, monkeypatch, replaced=()):
    members = {f"bin/{name}": b"MZ" + name.encode() for name in build_desktop.FFMPEG_BINARIES}
    members.update({name: name.encode() for name in build_desktop.FFMPEG_TEXTS})
    members.update(replaced)
    archive, source = tmp_path / "ffmpeg.zip", tmp_path / "source.tar.gz"
    with zipfile.ZipFile(archive, "w") as bundle:
        for name, data in members.items():
            if data is not None:
                bundle.writestr(name, data)
    source.write_bytes(b"source")
    monkeypatch.setattr(build_desktop, "FFMPEG_ZIP_SHA256", build_desktop.digest(archive))
    monkeypatch.setattr(build_desktop, "FFMPEG_SOURCE_SHA256", build_desktop.digest(source))
    app = tmp_path / "app"
    (app / "bin").mkdir(parents=True)
    return app, archive, source


def test_ffmpeg_ships_with_licenses_notice_and_source(tmp_path, monkeypatch):
    app, archive, source = _inputs(tmp_path, monkeypatch)
    build_desktop.install_ffmpeg(app, archive, source)
    assert sorted(path.name for path in (app / "bin").iterdir()) == sorted(build_desktop.FFMPEG_BINARIES)
    for member, name in build_desktop.FFMPEG_TEXTS.items():
        assert (app / name).read_bytes() == member.encode()
    assert (app / build_desktop.FFMPEG_SOURCE_NAME).read_bytes() == b"source"
    notice = (app / "FFMPEG-LGPL-NOTICE.txt").read_text(encoding="utf-8")
    assert "based in part on the work of the Independent JPEG Group" in notice


@pytest.mark.parametrize("changed", ["ffmpeg.zip", "source.tar.gz"])
def test_ffmpeg_rejects_an_unpinned_input(tmp_path, monkeypatch, changed):
    app, archive, source = _inputs(tmp_path, monkeypatch)
    with (tmp_path / changed).open("ab") as stream:
        stream.write(b"x")
    with pytest.raises(ValueError, match=changed):
        build_desktop.install_ffmpeg(app, archive, source)
    assert not list((app / "bin").iterdir())


@pytest.mark.parametrize("member, data", [("LICENSE.txt", b""), ("LICENSE-opus.txt", None),
                                          ("bin/avutil-61.dll", b"not a program")])
def test_ffmpeg_rejects_an_incomplete_archive(tmp_path, monkeypatch, member, data):
    app, archive, source = _inputs(tmp_path, monkeypatch, {member: data})
    with pytest.raises((ValueError, KeyError)):
        build_desktop.install_ffmpeg(app, archive, source)


def _whisper_zip(tmp_path, monkeypatch, replaced=()):
    members = {f"bin/{name}": b"MZ" + name.encode() for name in build_desktop.WHISPER_BINARIES}
    members.update({name: name.encode() for name in build_desktop.WHISPER_TEXTS})
    members.update(replaced)
    archive = tmp_path / "whisper.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        for name, data in members.items():
            if data is not None:
                bundle.writestr(name, data)
    monkeypatch.setattr(build_desktop, "WHISPER_ZIP_SHA256", build_desktop.digest(archive))
    app = tmp_path / "app"
    (app / "bin").mkdir(parents=True)
    return app, archive


def test_whisper_ships_with_its_notices(tmp_path, monkeypatch):
    app, archive = _whisper_zip(tmp_path, monkeypatch)
    build_desktop.install_whisper(app, archive)
    assert sorted(path.name for path in (app / "bin").iterdir()) == sorted(build_desktop.WHISPER_BINARIES)
    for member, name in build_desktop.WHISPER_TEXTS.items():
        assert (app / name).read_bytes() == member.encode()
    notice = (app / build_desktop.WHISPER_THIRD_PARTY_NOTICE_NAME).read_text(encoding="utf-8")
    for required in (
        "Copyright (c) 2023 Jeffrey Quesnelle and Bowen Peng",
        "Copyright (c) 2017 Sean Barrett",
        "ALTERNATIVE B - Public Domain",
        "Copyright (c) 1999-2022, Arm Limited.",
        "LLVM Exceptions to the Apache 2.0 License",
    ):
        assert required in notice


def test_whisper_rejects_an_unpinned_zip(tmp_path, monkeypatch):
    app, archive = _whisper_zip(tmp_path, monkeypatch)
    with archive.open("ab") as stream:
        stream.write(b"x")
    with pytest.raises(ValueError, match="whisper.zip"):
        build_desktop.install_whisper(app, archive)
    assert not list((app / "bin").iterdir())
    assert not (app / build_desktop.WHISPER_THIRD_PARTY_NOTICE_NAME).exists()


@pytest.mark.parametrize("member", ["LICENSE.txt", "bin/libwhisper.dll"])
def test_whisper_rejects_an_incomplete_zip(tmp_path, monkeypatch, member):
    app, archive = _whisper_zip(tmp_path, monkeypatch, {member: None})
    with pytest.raises(KeyError):
        build_desktop.install_whisper(app, archive)
    assert not (app / build_desktop.WHISPER_THIRD_PARTY_NOTICE_NAME).exists()


def test_whisper_model_ships_with_openai_license(tmp_path, monkeypatch):
    model = tmp_path / "ggml-base.bin"
    model.write_bytes(b"model")
    app = tmp_path / "app"
    (app / "bin").mkdir(parents=True)
    monkeypatch.setattr(build_desktop, "obtain", lambda cache, name: model)
    build_desktop.install_whisper_model(tmp_path, app)
    assert (app / "bin/ggml-base.bin").read_bytes() == b"model"
    notice = (app / build_desktop.WHISPER_MODEL_LICENSE_NAME).read_text(encoding="utf-8")
    assert "Copyright (c) 2022 OpenAI" in notice
    assert "MIT License" in notice


def _crypto_wheels(tmp_path, monkeypatch, sboms=None, empty_members=()):
    if sboms is None:
        sboms = (
            "cryptography-51.0.1.dist-info/sboms/sbom.json",
            "cryptography-51.0.1.dist-info/sboms/cryptography-rust.cyclonedx.json",
        )
    empty = set(empty_members)
    specs = {
        "pycparser.whl": ("pycparser-3.12.dist-info/licenses/LICENSE",),
        "cffi.whl": ("cffi-2.1.1.dist-info/licenses/LICENSE",),
        "cryptography.whl": (
            "cryptography-51.0.1.dist-info/licenses/LICENSE",
            "cryptography-51.0.1.dist-info/licenses/LICENSE.APACHE",
            "cryptography-51.0.1.dist-info/licenses/LICENSE.BSD",
            *sboms,
        ),
    }
    wheels = {}
    for name, members in specs.items():
        path = tmp_path / name
        with zipfile.ZipFile(path, "w") as bundle:
            for member in members:
                bundle.writestr(member, b"" if member in empty else member.encode())
        wheels[name] = path
    monkeypatch.setattr(build_desktop, "obtain", lambda cache, name: wheels[name])
    runtime = tmp_path / "app" / "python"
    runtime.mkdir(parents=True)
    return runtime


def test_phone_crypto_ships_with_openssl_and_rust_crate_notices(tmp_path, monkeypatch):
    runtime = _crypto_wheels(tmp_path, monkeypatch)
    build_desktop.install_phone_crypto(tmp_path, runtime)
    assert (runtime / "cryptography-51.0.1.dist-info/sboms/sbom.json").is_file()
    assert (runtime / "cryptography-51.0.1.dist-info/sboms/cryptography-rust.cyclonedx.json").is_file()
    notice = (runtime.parent / build_desktop.CRYPTOGRAPHY_THIRD_PARTY_NOTICE_NAME).read_text(encoding="utf-8")
    for required in (
        "OpenSSL 4.1.1",
        "cb6a1080edd2f71fd0cf785d57df479fe67998aa166151f407cb50e50db8fc62",
        "OpenSSL Software Foundation, Inc.",
        "self_cell 1.3.0 (Apache-2.0 OR GPL-2.0-only)",
        "Apache-2.0 is elected",
        "Copyright (c) Alex Gaynor and individual contributors.",
        "Copyright © 1991-2023 Unicode, Inc.",
        "Copyright 2011-2017 Google Inc.",
        "Copyright (c) 2016 Jonathan Creekmore",
        "Copyright (c) 2014 Alex Crichton",
        "Copyright (c) 2017-present PyO3 Project and Contributors.",
        "LLVM Exceptions to the Apache 2.0 License",
    ):
        assert required in notice
    section2 = notice.split("2. Rust crates")[1].split("3. Verbatim notices")[0]
    section3 = notice.split("3. Verbatim notices")[1]
    listed = re.findall(r"  - ([^\s]+ [^\s]+) \(", section2)
    internal = [c for c in listed if c.startswith("cryptography-")]
    external = [c for c in listed if not c.startswith("cryptography-")]
    assert len(listed) == 40
    assert len(internal) == 7
    assert len(external) == 33
    noticed = set()
    for header in re.findall(r"^\[([^\]]+)\]$", section3, re.M):
        for part in header.split(", "):
            match = re.match(r"([^\s]+ [^\s]+) \(", part)
            assert match, f"unexpected notice header entry: {part}"
            noticed.add(match.group(1))
    assert len(noticed) == 32
    assert set(external) - noticed == {"self_cell 1.3.0"}
    assert noticed - set(external) == set()


@pytest.mark.parametrize(
    "sboms",
    [
        (),
        ("cryptography-51.0.1.dist-info/sboms/sbom.json",),
        ("cryptography-51.0.1.dist-info/sboms/cryptography-rust.cyclonedx.json",),
        (
            "cryptography-51.0.1.dist-info/sboms/other-1.json",
            "cryptography-51.0.1.dist-info/sboms/other-2.json",
        ),
    ],
)
def test_phone_crypto_rejects_missing_or_wrong_cryptography_sbom(tmp_path, monkeypatch, sboms):
    runtime = _crypto_wheels(tmp_path, monkeypatch, sboms=sboms)
    with pytest.raises(ValueError, match="Missing SBOM in cryptography.whl"):
        build_desktop.install_phone_crypto(tmp_path, runtime)
    assert not (runtime.parent / build_desktop.CRYPTOGRAPHY_THIRD_PARTY_NOTICE_NAME).exists()


@pytest.mark.parametrize(
    "empty_member",
    [
        "cryptography-51.0.1.dist-info/sboms/sbom.json",
        "cryptography-51.0.1.dist-info/sboms/cryptography-rust.cyclonedx.json",
    ],
)
def test_phone_crypto_rejects_empty_cryptography_sbom(tmp_path, monkeypatch, empty_member):
    runtime = _crypto_wheels(tmp_path, monkeypatch, empty_members=(empty_member,))
    with pytest.raises(ValueError, match="Missing license"):
        build_desktop.install_phone_crypto(tmp_path, runtime)
    assert not (runtime.parent / build_desktop.CRYPTOGRAPHY_THIRD_PARTY_NOTICE_NAME).exists()


def uninstall(commands, install):
    for line in commands:
        command, target = line.split(" ", 1)
        path = install.joinpath(*target.strip('"').split("\\")[1:])
        if command == "Delete":
            for found in path.parent.glob("*"):
                if found.is_file() and fnmatch.fnmatchcase(found.name, path.name):
                    found.unlink()
        elif path.is_dir() and not any(path.iterdir()):
            path.rmdir()


def write(root, *names):
    for name in names:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(b"x")


def test_uninstall_removes_bytecode_made_after_install_and_keeps_other_files():
    shipped = ("RealMinute.exe", "resources/app/scripts/local_server.py",
               "resources/app/server/src/realminute/web.py")
    with TemporaryDirectory() as tmp:
        payload, install, outside = (Path(tmp) / name for name in ("payload", "install", "outside"))
        write(payload, *shipped)
        write(install, *shipped,
              "resources/app/scripts/__pycache__/local_server.cpython-313.pyc",
              "resources/app/server/src/realminute/__pycache__/web.cpython-313.pyc")
        write(outside, "__pycache__/keep.pyc")
        uninstall(build_desktop.removal_commands(payload), install)
        assert list(install.rglob("*")) == []
        assert (outside / "__pycache__/keep.pyc").is_file()

        write(install, "resources/app/notes.txt", "resources/app/__pycache__/notes.txt", "mine/__pycache__/a.pyc")
        uninstall(build_desktop.removal_commands(payload), install)
        assert sorted(p.relative_to(install).as_posix() for p in install.rglob("*") if p.is_file()) == [
            "mine/__pycache__/a.pyc", "resources/app/__pycache__/notes.txt", "resources/app/notes.txt"]


def test_database_client_ships_with_lgpl_notice_and_hash_pins(tmp_path, monkeypatch):
    for name in ("psycopg.whl", "psycopg-binary.whl"):
        url, expected = build_desktop.INPUTS[name]
        assert url.startswith("https://files.pythonhosted.org/")
        assert re.fullmatch(r"[0-9a-f]{64}", expected)

    wheels = {}
    for name, member in (
        ("psycopg.whl", "psycopg-3.3.9.dist-info/licenses/LICENSE.txt"),
        ("psycopg-binary.whl", "psycopg_binary-3.3.9.dist-info/licenses/LICENSE.txt"),
    ):
        path = tmp_path / name
        with zipfile.ZipFile(path, "w") as bundle:
            bundle.writestr(member.rsplit("/", 1)[0] + "/", b"")
            bundle.writestr(member, b"LGPL-3.0")
        wheels[name] = path
    monkeypatch.setattr(build_desktop, "obtain", lambda cache, name: wheels[name])
    runtime = tmp_path / "app" / "python"
    runtime.mkdir(parents=True)
    build_desktop.install_database_client(tmp_path, runtime)
    notice = (runtime.parent / build_desktop.PSYCOPG_NOTICE_NAME).read_text(encoding="utf-8")
    assert "LGPL-3.0-only" in notice
    assert "libpq" in notice
    assert "OpenSSL 3.6.5" in notice
    assert "Replacing the libraries" in notice
    assert "Corresponding source" in notice
    assert "psycopg-3.3.9-source.tar.gz" in notice
    assert "GPL-3.0.txt" in notice
    assert "POSTGRESQL-LICENSE.txt" in notice
    assert "Verify the exact OpenSSL version" not in notice

    setup_nsi = (Path(__file__).resolve().parents[1] / "apps/desktop/setup.nsi").read_text(encoding="utf-8")
    assert "cmdkey.exe" in setup_nsi and "/delete:RealMinute/desktop/postgres" in setup_nsi


def test_database_client_rejects_missing_license(tmp_path, monkeypatch):
    wheels = {}
    for name in ("psycopg.whl", "psycopg-binary.whl"):
        path = tmp_path / name
        with zipfile.ZipFile(path, "w") as bundle:
            bundle.writestr("psycopg/init.py", b"x")
        wheels[name] = path
    monkeypatch.setattr(build_desktop, "obtain", lambda cache, name: wheels[name])
    runtime = tmp_path / "app" / "python"
    runtime.mkdir(parents=True)
    with pytest.raises(ValueError, match="Missing license"):
        build_desktop.install_database_client(tmp_path, runtime)
    assert not (runtime.parent / build_desktop.PSYCOPG_NOTICE_NAME).exists()


def _restic_download(tmp_path, monkeypatch, members):
    served = _zip(tmp_path / "served.zip", members).read_bytes()
    monkeypatch.setitem(build_desktop.INPUTS, "restic.zip",
                        ("https://example.com/restic.zip", hashlib.sha256(served).hexdigest()))
    monkeypatch.setattr(build_desktop.urllib.request, "urlopen", lambda *_, **__: io.BytesIO(served))
    app, cache = tmp_path / "app", tmp_path / "cache"
    (app / "bin").mkdir(parents=True)
    cache.mkdir()
    return app, cache


def test_restic_ships_with_its_license_notices(tmp_path, monkeypatch):
    app, cache = _restic_download(tmp_path, monkeypatch, {build_desktop.RESTIC_MEMBER: b"MZrestic"})
    build_desktop.install_restic(cache, app)
    assert (app / "bin/restic.exe").read_bytes() == b"MZrestic"
    assert (app / build_desktop.RESTIC_NOTICE_NAME).read_bytes() == (
        build_desktop.ROOT / "docs/restic-notices.md").read_bytes()


@pytest.mark.parametrize("where", ["download", "cache"])
def test_restic_rejects_an_unpinned_zip(tmp_path, monkeypatch, where):
    app, cache = _restic_download(tmp_path, monkeypatch, {build_desktop.RESTIC_MEMBER: b"MZ"})
    other = _zip(tmp_path / "other.zip", {build_desktop.RESTIC_MEMBER: b"MZother"})
    if where == "download":
        monkeypatch.setattr(build_desktop.urllib.request, "urlopen", lambda *_, **__: io.BytesIO(other.read_bytes()))
    else:
        shutil.copy(other, cache / "restic.zip")
    with pytest.raises(ValueError, match="restic.zip"):
        build_desktop.install_restic(cache, app)
    assert not (app / "bin/restic.exe").exists()
    assert (cache / "restic.zip").exists() == (where == "cache")


@pytest.mark.parametrize("members", [{"other.exe": b"MZ"}, {build_desktop.RESTIC_MEMBER: b"not a program"}])
def test_restic_rejects_a_zip_without_the_program(tmp_path, monkeypatch, members):
    app, cache = _restic_download(tmp_path, monkeypatch, members)
    with pytest.raises((KeyError, ValueError)):
        build_desktop.install_restic(cache, app)
    assert not (app / "bin/restic.exe").exists()


def test_restic_notices_describe_the_pinned_build():
    url, sha256 = build_desktop.INPUTS["restic.zip"]
    for name in ("restic-notices.md", "third-party-notices.md"):
        text = (build_desktop.ROOT / "docs" / name).read_text(encoding="utf-8")
        assert sha256 in text and url in text, name


def test_restic_notice_generator_takes_the_license_headers_of_linked_packages():
    mit = b"// Copyright Example\n//\n// Permission is hereby granted, free of charge\n\npackage a\n"
    program = b"\0/home/build/go/pkg/mod/example.com/!up@v1.0.0/linked/code.go\0/usr/local/go/src/math/bits.go\0"
    linked = generate_restic_notices.linked_folders(program)
    files = [("example.com/!up@v1.0.0/linked/code.go", mit),
             ("example.com/!up@v1.0.0/linked/tables.go", b"/* Redistribution and use */\npackage a\n"),
             ("example.com/!up@v1.0.0/linked/plain.go", b"// Licensed under the Apache License\npackage a\n"),
             ("example.com/!up@v1.0.0/linked/code_test.go", mit),
             ("example.com/!up@v1.0.0/unlinked/code.go", mit),
             ("math/sqrt.go", b"// Permission to use, copy, modify\npackage math\n")]
    found = dict(generate_restic_notices.header_licenses(files, linked))
    assert set(found) == {files[0][0], files[1][0], "math/sqrt.go"}
    assert found[files[0][0]] == "Copyright Example\n\nPermission is hereby granted, free of charge"


@pytest.mark.parametrize("copyright_line, grant", [
    ("Copyright 2014 Matthew Endsley", "Redistributions in binary form must reproduce the above copyright"),
    ("Copyright (c) 2019 Segment.io, Inc.", "Permission is hereby granted, free of charge"),
    ("Copyright 2008 Google Inc.", "Redistributions in binary form must reproduce"),
    ("rfc2268", "licensed under the MIT license"),
    ("Lucent Technologies", "Permission is hereby granted, free of charge"),
    ("Sun Microsystems", "provided that this notice"),
    ("fiat-crypto", "Redistributions of source code must retain"),
])
def test_restic_notices_carry_the_licenses_written_in_source_headers(copyright_line, grant):
    text = (build_desktop.ROOT / "docs/restic-notices.md").read_text(encoding="utf-8")
    sections = re.split(r"\n-{80}\n", text)
    assert any(copyright_line in section and grant in section for section in sections)


def test_restic_notices_carry_the_licenses_of_embedded_data():
    text = (build_desktop.ROOT / "docs/restic-notices.md").read_text(encoding="utf-8")
    assert re.search(r"^- MPL-2\.0: Public Suffix List, .* Source: https://raw\.githubusercontent\.com/publicsuffix/list/"
                     r"d6c92f1bbb7433e5db7b8405c25d4035fb8ff376/public_suffix_list\.dat$", text, re.MULTILINE)
    sections = re.split(r"\n-{80}\n", text)
    for owner, grant in (("Unicode, Inc.", "UNICODE LICENSE V3"), ("Copyright © WHATWG", "BSD 3-Clause License")):
        assert any(owner in section and grant in section for section in sections), owner


@pytest.mark.parametrize("table, source", [
    (b"no revision here", b"Mozilla Public\n// License, v. 2.0"),
    (b"public_suffix_list.dat, git revision " + b"a" * 40, b"another license"),
])
def test_restic_notice_generator_stops_without_the_suffix_list_notice(monkeypatch, table, source):
    monkeypatch.setattr(generate_restic_notices, "fetch", lambda url: source)
    with pytest.raises(ValueError, match="Public Suffix List"):
        generate_restic_notices.suffix_list_notice(table)


def test_search_connector_ships_hash_pinned_with_pywin32_on_the_python_path(tmp_path, monkeypatch):
    for url, expected in build_desktop.CONNECTOR_WHEELS.values():
        assert url.startswith("https://files.pythonhosted.org/") and re.fullmatch(r"[0-9a-f]{64}", expected)
    wheels = {}
    for name in build_desktop.CONNECTOR_WHEELS:
        members = {f"{name[:-4]}-0.dist-info/licenses/LICENSE": b"text"}
        if name == "pywin32.whl":
            members.update({"pywin32_system32/pywintypes313.dll": b"MZ", "win32/lib/pywintypes.py": b"x",
                            "pythonwin/mfc140u.dll": b"MZ"})
        wheels[name] = _zip(tmp_path / name, members)
    monkeypatch.setattr(build_desktop, "obtain", lambda cache, name: wheels[name])
    runtime = tmp_path / "app" / "python"
    runtime.mkdir(parents=True)
    (runtime / "python313._pth").write_text("python313.zip\n.\n", encoding="utf-8")

    build_desktop.install_connector(tmp_path, runtime)

    assert (runtime / "python313._pth").read_text(encoding="utf-8") == "python313.zip\n.\nwin32\nwin32/lib\n"
    assert (runtime / "pywintypes313.dll").is_file() and not (runtime / "pythonwin").exists()
    assert "certifi" in (runtime.parent / build_desktop.CONNECTOR_NOTICE_NAME).read_text(encoding="utf-8")


def test_install_terms_are_written_for_the_nsis_license_page(tmp_path):
    build_desktop.install_terms(tmp_path)
    data = (tmp_path / "INSTALL-TERMS-ko.txt").read_bytes()
    assert data.startswith(b"\xef\xbb\xbfRealMinute")
    assert data.count(b"\n") == data.count(b"\r\n") > 0
    assert any("INSTALL-TERMS-ko.txt" in line for line in build_desktop.removal_commands(tmp_path))


def _zip(path, members):
    with zipfile.ZipFile(path, "w") as bundle:
        for name, data in members.items():
            bundle.writestr(name, data)
    return path


def _pin_stand_in_kordoc(monkeypatch, archive):
    expected = build_desktop.digest(archive)
    install = build_desktop.install_kordoc

    def install_with_pins(app, bundle):
        with monkeypatch.context() as pins:
            if bundle == archive:
                pins.setattr(build_desktop, "KORDOC_ZIP_SHA256", expected)
                pins.setattr(build_desktop, "KORDOC_CLI_SHA256", hashlib.sha256(b"#! /usr/bin/env node").hexdigest())
            install(app, bundle)

    monkeypatch.setattr(build_desktop, "install_kordoc", install_with_pins)


def _assemble_with_stand_in_inputs(tmp_path, monkeypatch, dropped=None):
    dist, out, cache = tmp_path / "dist", tmp_path / "out", tmp_path / "cache"
    out.mkdir()
    cache.mkdir()
    _write_dist(dist)
    monkeypatch.setattr(build_desktop, "RHWP_WASM_SHA256", build_desktop.digest(dist / "meetings-app.wasm"))
    web_notices = tmp_path / "web-notices.txt"
    web_notices.write_text("notice", encoding="utf-8")
    package(dist, out, web_notices=web_notices)
    source = tmp_path / "source.tar.gz"
    with tarfile.open(next(out.iterdir())) as full, tarfile.open(source, "w:gz") as kept:
        for item in full:
            if item.name != dropped:
                kept.addfile(item, full.extractfile(item))

    wheel_licenses = {
        "tzdata.whl": ("tzdata-2026.6.dist-info/licenses/LICENSE",
                       "tzdata-2026.6.dist-info/licenses/licenses/LICENSE_APACHE"),
        "cryptography.whl": tuple(f"cryptography-51.0.1.dist-info/{name}" for name in (
            "licenses/LICENSE", "licenses/LICENSE.APACHE", "licenses/LICENSE.BSD",
            "sboms/sbom.json", "sboms/cryptography-rust.cyclonedx.json")),
        "cffi.whl": ("cffi-2.1.1.dist-info/licenses/LICENSE",),
        "pycparser.whl": ("pycparser-3.12.dist-info/licenses/LICENSE",),
        "pyyaml.whl": ("pyyaml-6.0.3.dist-info/licenses/LICENSE",),
        "psycopg.whl": ("psycopg-3.3.9.dist-info/licenses/LICENSE.txt",),
        "psycopg-binary.whl": ("psycopg_binary-3.3.9.dist-info/licenses/LICENSE.txt",),
        **{name: (f"{name[:-4]}-0.dist-info/licenses/LICENSE",) for name in build_desktop.CONNECTOR_WHEELS},
    }
    inputs = {name: _zip(cache / name, {member: b"text" for member in members})
              for name, members in wheel_licenses.items()}
    inputs["electron.zip"] = _zip(cache / "electron.zip", {name: b"text" for name in (
        "LICENSE", "LICENSES.chromium.html", "electron.exe", "resources/default_app.asar")})
    inputs["python.zip"] = _zip(cache / "python.zip", {
        "python.exe": b"MZ", "LICENSE.txt": b"text", "python313._pth": b"python313.zip\n.\n"})
    inputs["restic.zip"] = _zip(cache / "restic.zip", {build_desktop.RESTIC_MEMBER: b"MZ"})
    prefix = build_desktop.NODE_ZIP_NAME[:-4] + "/"
    inputs["node.zip"] = _zip(cache / "node.zip", {prefix + "node.exe": b"MZ", prefix + "LICENSE": b"Node MIT"})
    monkeypatch.setitem(build_desktop.INPUTS, "node.zip", (build_desktop.INPUTS["node.zip"][0],
                                                           build_desktop.digest(inputs["node.zip"])))
    monkeypatch.setattr(build_desktop, "NODE_EXE_SHA256", hashlib.sha256(b"MZ").hexdigest())
    for name in ("ggml-base.bin", build_desktop.DOCFIT_LICENSE, *build_desktop.DOWNLOADED_LICENSE_FILES):
        inputs[name] = cache / name
        inputs[name].write_bytes(b"text")
    monkeypatch.setattr(build_desktop, "obtain", lambda _, name: inputs[name])

    whisper = _zip(cache / "whisper.zip", {
        **{f"bin/{name}": b"MZ" for name in build_desktop.WHISPER_BINARIES},
        **{name: b"text" for name in build_desktop.WHISPER_TEXTS}})
    monkeypatch.setattr(build_desktop, "WHISPER_ZIP_SHA256", build_desktop.digest(whisper))
    _, ffmpeg, ffmpeg_source = _inputs(cache, monkeypatch)
    electron_source = cache / "electron-ffmpeg.tar.gz"
    electron_source.write_bytes(gzip.compress(b"source"))
    monkeypatch.setattr(build_desktop, "ELECTRON_FFMPEG_SOURCE_TAR_SHA256", hashlib.sha256(b"source").hexdigest())

    kordoc = _zip(cache / "kordoc.zip", {
        "kordoc/dist/cli.js": b"#! /usr/bin/env node",
        "kordoc/LICENSE": b"MIT License\n\nCopyright (c) 2026 chrisryugj\n",
        "kordoc/NOTICE": b"kordoc third-party notices",
        "kordoc/package.json": json.dumps({"version": build_desktop.KORDOC_VERSION}).encode(),
        "kordoc/THIRD_PARTY/apache-2.0.LICENSE": b"Apache",
        "node_modules/cfb/LICENSE": b"Apache",
    })
    _pin_stand_in_kordoc(monkeypatch, kordoc)
    stage = tmp_path / "stage"
    build_desktop.assemble(cache, source, stage, whisper, ffmpeg, ffmpeg_source, electron_source, kordoc)
    return stage / "payload/resources/app"


def test_installer_ships_every_file_its_notices_name(tmp_path, monkeypatch):
    app = _assemble_with_stand_in_inputs(tmp_path, monkeypatch)
    assert (app / "bin/kordoc/THIRD_PARTY/hwp-auto-docfit.LICENSE").read_bytes() == b"text"
    for name in (*build_desktop.DOWNLOADED_LICENSE_FILES, electron_ffmpeg_source.NAME,
                 "bin/restic.exe", build_desktop.RESTIC_NOTICE_NAME,
                 "bin/node.exe", "bin/kordoc/dist/cli.js", "bin/kordoc/NOTICE",
                 "bin/node_modules/cfb/LICENSE", build_desktop.NODE_LICENSE_NAME,
                 build_desktop.KORDOC_LICENSE_NAME, build_desktop.KORDOC_NOTICE_NAME,
                 "docs/third-party-notices.md", "docs/rhwp-crate-notices.md", "apps/web/LICENSE-Pretendard.md",
                 "docs/connector-crate-notices.md"):
        assert (app / name).is_file(), name


@pytest.mark.parametrize("dropped", ["docs/third-party-notices.md", "docs/rhwp-crate-notices.md",
                                     "docs/connector-crate-notices.md",
                                     "apps/web/LICENSE-Pretendard.md"])
def test_installer_build_fails_when_a_named_document_is_left_out(tmp_path, monkeypatch, dropped):
    with pytest.raises(ValueError, match=re.escape(dropped)):
        _assemble_with_stand_in_inputs(tmp_path, monkeypatch, dropped)


@pytest.mark.parametrize("dropped", [*build_desktop.DOWNLOADED_LICENSE_FILES, electron_ffmpeg_source.NAME])
def test_installer_build_fails_when_a_license_or_source_file_is_left_out(tmp_path, monkeypatch, dropped):
    monkeypatch.setattr(build_desktop, "DOWNLOADED_LICENSE_FILES", tuple(
        name for name in build_desktop.DOWNLOADED_LICENSE_FILES if name != dropped))
    if dropped == electron_ffmpeg_source.NAME:
        monkeypatch.setattr(build_desktop, "install_electron_ffmpeg_source", lambda app, source: None)
    with pytest.raises(ValueError, match=re.escape(dropped)):
        _assemble_with_stand_in_inputs(tmp_path, monkeypatch)


def test_electron_ffmpeg_source_rejects_an_unpinned_bundle(tmp_path):
    source = tmp_path / "other.tar.gz"
    source.write_bytes(gzip.compress(b"other"))
    with pytest.raises(ValueError, match="hash mismatch"):
        build_desktop.install_electron_ffmpeg_source(tmp_path, source)
    assert not (tmp_path / electron_ffmpeg_source.NAME).exists()


def test_electron_ffmpeg_source_bundle_does_not_depend_on_fetch_metadata(tmp_path):
    def tree(mtime):
        buffer = io.BytesIO()
        with tarfile.open(mode="w", fileobj=buffer) as archive:
            info = tarfile.TarInfo("COPYING.LGPLv2.1")
            info.size, info.mtime, info.uname = 4, mtime, f"user{mtime}"
            archive.addfile(info, io.BytesIO(b"LGPL"))
        return (("ffmpeg", buffer.getvalue()),)

    first = electron_ffmpeg_source.bundle(tree(1), tmp_path)
    assert electron_ffmpeg_source.bundle(tree(2), tmp_path) == first
    with tarfile.open(tmp_path / electron_ffmpeg_source.NAME) as archive:
        assert archive.getnames() == ["README.txt", "ffmpeg/COPYING.LGPLv2.1"]


def test_installer_build_fails_on_a_missing_file_named_before_a_korean_particle(tmp_path):
    app = tmp_path / "resources/app"
    app.mkdir(parents=True)
    for name in build_desktop.SHIPPED_TEXTS_NAMING_FILES:
        (app / name).write_text("notice", encoding="utf-8")
    (tmp_path / "INSTALL-TERMS-ko.txt").write_text("방법은 resources\\app\\PSYCOPG-LGPL-NOTICE.txt에 있습니다.",
                                                   encoding="utf-8")
    (app / build_desktop.PSYCOPG_NOTICE_NAME).write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="PSYCOPG-LGPL-NOTICE"):
        build_desktop.require_referenced_files(tmp_path)


@pytest.mark.parametrize("data, accepted", [(b"rebuilt", True), (b"from npm", False)])
def test_installer_takes_only_the_pinned_rhwp_wasm(tmp_path, monkeypatch, data, accepted):
    wasm = tmp_path / "apps/web/dist/meetings-app.wasm"
    wasm.parent.mkdir(parents=True)
    wasm.write_bytes(data)
    pinned = tmp_path / "pinned"
    pinned.write_bytes(b"rebuilt")
    monkeypatch.setattr(build_desktop, "RHWP_WASM_SHA256", build_desktop.digest(pinned))
    if accepted:
        build_desktop.require_rhwp_without_nimbus_widths(tmp_path)
    else:
        with pytest.raises(ValueError, match="hash mismatch"):
            build_desktop.require_rhwp_without_nimbus_widths(tmp_path)


def _node_inputs(tmp_path, monkeypatch):
    prefix = build_desktop.NODE_ZIP_NAME[:-4] + "/"
    archive = _zip(tmp_path / "node.zip", {prefix + "node.exe": b"MZ", prefix + "LICENSE": b"Node MIT"})
    monkeypatch.setattr(build_desktop, "NODE_EXE_SHA256", hashlib.sha256(b"MZ").hexdigest())
    monkeypatch.setattr(build_desktop, "obtain", lambda _, name: archive)
    app = tmp_path / "app"
    (app / "bin").mkdir(parents=True)
    return app, archive


def test_node_installs_the_pinned_executable_and_its_license(tmp_path, monkeypatch):
    app, archive = _node_inputs(tmp_path, monkeypatch)
    monkeypatch.setitem(build_desktop.INPUTS, "node.zip", (build_desktop.INPUTS["node.zip"][0],
                                                           build_desktop.digest(archive)))
    build_desktop.install_node(tmp_path, app)
    assert (app / "bin/node.exe").read_bytes() == b"MZ"
    assert (app / build_desktop.NODE_LICENSE_NAME).read_text(encoding="utf-8") == "Node MIT"


@pytest.mark.parametrize("program", [b"not-pe", b"MZ-tampered"])
def test_node_rejects_an_unpinned_executable(tmp_path, monkeypatch, program):
    app, archive = _node_inputs(tmp_path, monkeypatch)
    prefix = build_desktop.NODE_ZIP_NAME[:-4] + "/"
    archive = _zip(tmp_path / "node.zip", {prefix + "node.exe": program, prefix + "LICENSE": b"Node MIT"})
    monkeypatch.setattr(build_desktop, "obtain", lambda _, name: archive)
    monkeypatch.setitem(build_desktop.INPUTS, "node.zip", (build_desktop.INPUTS["node.zip"][0],
                                                           build_desktop.digest(archive)))
    with pytest.raises(ValueError, match=build_desktop.NODE_ZIP_NAME):
        build_desktop.install_node(tmp_path, app)
    assert not (app / "bin/node.exe").exists()


def _kordoc_bundle(tmp_path, monkeypatch, replaced=None):
    members = {
        "kordoc/dist/cli.js": b"#! /usr/bin/env node",
        "kordoc/LICENSE": b"MIT License\n\nCopyright (c) 2026 chrisryugj\n",
        "kordoc/NOTICE": b"kordoc notice",
        "kordoc/package.json": json.dumps({"version": build_desktop.KORDOC_VERSION}).encode(),
        "kordoc/THIRD_PARTY/apache-2.0.LICENSE": b"Apache",
        "node_modules/cfb/LICENSE": b"Apache",
        **(replaced or {}),
    }
    bundle = _zip(tmp_path / "kordoc.zip", {name: data for name, data in members.items() if data is not None})
    _pin_stand_in_kordoc(monkeypatch, bundle)
    app = tmp_path / "app"
    (app / "bin").mkdir(parents=True)
    return app, bundle


def test_kordoc_bundle_installs_code_and_notices(tmp_path, monkeypatch):
    app, bundle = _kordoc_bundle(tmp_path, monkeypatch)
    build_desktop.install_kordoc(app, bundle)
    assert (app / "bin/kordoc/dist/cli.js").is_file()
    assert (app / "bin/kordoc/THIRD_PARTY/apache-2.0.LICENSE").is_file()
    assert (app / "bin/node_modules/cfb/LICENSE").is_file()
    assert (app / build_desktop.KORDOC_LICENSE_NAME).read_text(encoding="utf-8").startswith("MIT License")
    assert (app / build_desktop.KORDOC_NOTICE_NAME).read_text(encoding="utf-8") == "kordoc notice"


@pytest.mark.parametrize("cli", [b"tampered", b""])
def test_kordoc_rejects_an_unpinned_cli(tmp_path, monkeypatch, cli):
    app, bundle = _kordoc_bundle(tmp_path, monkeypatch, {"kordoc/dist/cli.js": cli})
    with pytest.raises(ValueError, match="kordoc/dist/cli.js"):
        build_desktop.install_kordoc(app, bundle)
    assert not (app / build_desktop.KORDOC_LICENSE_NAME).exists()


@pytest.mark.parametrize("member", ["kordoc/dist/cli.js", "kordoc/LICENSE", "kordoc/NOTICE",
                                    "kordoc/THIRD_PARTY/apache-2.0.LICENSE"])
def test_kordoc_rejects_an_incomplete_bundle(tmp_path, monkeypatch, member):
    app, bundle = _kordoc_bundle(tmp_path, monkeypatch, {member: None})
    with pytest.raises(ValueError, match=re.escape(member)):
        build_desktop.install_kordoc(app, bundle)
    assert not (app / build_desktop.KORDOC_LICENSE_NAME).exists()


def test_installer_builder_starts_in_isolated_mode():
    script = Path(build_desktop.__file__)
    run = subprocess.run([sys.executable, "-I", str(script), "--help"], capture_output=True, text=True)
    assert run.returncode == 0, run.stderr


def test_setup_mode_page_controls_stay_on_the_page():
    """A control past the page's bottom edge is cut off on screen, and dialog units give one 8u line."""
    script = (Path(__file__).resolve().parents[1] / "apps/desktop/setup.nsi").read_text(encoding="utf-8")
    page = script.split("Function ModePageCreate", 1)[1].split("FunctionEnd", 1)[0]
    rows = [(int(top), int(height))
            for top, height in re.findall(r"\$\{NSD_Create\w+\} \S+ (\d+)u? \S+ (\d+)u", page)]
    assert len(rows) == 8
    for (top, height), (below, _) in zip(rows, rows[1:]):
        assert top + height <= below
    top, height = rows[-1]
    assert top + height <= 130
    assert height >= 4 * 8


def _version_node(key, value=b"", value_length=0, text=1, children=()):
    body = bytearray(struct.pack("<HHH", 0, value_length, text) + (key + "\0").encode("utf-16-le"))
    for part in (value, *children):
        if part:
            body += bytes(-len(body) % 4) + part
    struct.pack_into("<H", body, 0, len(body))
    return bytes(body)


def _version_only_executable(strings):
    entries = [_version_node(key, (value + "\0").encode("utf-16-le"), len(value) + 1) for key, value in strings]
    version = _version_node("VS_VERSION_INFO", b"\x01" * 52, 52, 0, [
        _version_node("StringFileInfo", children=[_version_node("040904b0", children=entries)])])
    raw, address = 0x200, 0x1000
    directory = bytearray()
    for name, child in ((16, 0x80000000 | 24), (1, 0x80000000 | 48), (1033, 72)):
        directory += bytes(12) + struct.pack("<HHII", 0, 1, name, child)
    directory += struct.pack("<IIII", address + 88, len(version), 0, 0)
    head = bytearray(raw)
    head[:2] = b"MZ"
    struct.pack_into("<I", head, 0x3c, 0x40)
    head[0x40:0x44] = b"PE\0\0"
    struct.pack_into("<HHIIIHH", head, 0x44, 0x8664, 1, 0, 0, 0, 0, 0)
    struct.pack_into("<8sIIII", head, 0x58, b".rsrc", len(directory) + len(version), address,
                     len(directory) + len(version), raw)
    return bytes(head) + bytes(directory) + version


def _version_strings(data):
    size = struct.unpack_from("<I", data, 0x200 + 76)[0]
    version = data[0x200 + 88:0x200 + 88 + size]
    assert struct.unpack_from("<H", version)[0] == size

    def read(offset):
        length, value_length, text = struct.unpack_from("<HHH", version, offset)
        end = offset + 6
        while version[end:end + 2] != b"\0\0":
            end += 2
        key = version[offset + 6:end].decode("utf-16-le")
        value = end + 2 + (-(end + 2) % 4)
        value_size = value_length * (2 if text else 1)
        child = value + value_size + (-(value + value_size) % 4)
        if child >= offset + length:
            yield key, version[value:value + value_size].decode("utf-16-le", "replace").rstrip("\0")
        while child < offset + length:
            yield from read(child)
            child += struct.unpack_from("<H", version, child)[0]
            child += -child % 4

    return dict(read(0))


ELECTRON_STRINGS = (("CompanyName", "GitHub, Inc."), ("FileDescription", "Electron"),
                    ("LegalCopyright", "Copyright (C) 2015 GitHub, Inc. All rights reserved."),
                    ("ProductName", "Electron"), ("ProductVersion", "45.8.2"), ("SquirrelAwareVersion", "1"))


def test_app_executable_is_named_after_the_product(tmp_path):
    executable = tmp_path / "RealMinute.exe"
    original = _version_only_executable(ELECTRON_STRINGS)
    executable.write_bytes(original)
    build_desktop.brand_executable(executable)
    strings = _version_strings(executable.read_bytes())
    assert strings["ProductName"] == strings["FileDescription"] == "RealMinute"
    assert strings["CompanyName"] == "GitHub, Inc."
    assert strings["LegalCopyright"] == "Copyright (C) 2015 GitHub, Inc. All rights reserved."
    assert len(executable.read_bytes()) == len(original)


@pytest.mark.parametrize("strings", [ELECTRON_STRINGS[:3], (("ProductName", "E"),)])
def test_executable_without_room_or_product_name_stops_the_build(tmp_path, strings):
    executable = tmp_path / "RealMinute.exe"
    executable.write_bytes(_version_only_executable(strings))
    with pytest.raises(ValueError, match="version resource"):
        build_desktop.brand_executable(executable)


@pytest.mark.skipif(not os.environ.get("REALMINUTE_FUSES_TGZ"),
                    reason="set REALMINUTE_FUSES_TGZ to the pinned @electron/fuses tarball")
def test_app_executable_encrypts_cookies_and_refuses_to_run_as_node(tmp_path):
    shutil.copy(os.environ["REALMINUTE_FUSES_TGZ"], tmp_path / "fuses.tgz")
    executable = tmp_path / "RealMinute.exe"
    # Electron's stock fuse wire: sentinel, version 1, length, one ASCII state per fuse.
    before = b"MZ" + b"dL7pKGdnNz796PbbjQWNKmHXBZaB9tsX" + bytes([1, 9]) + b"101100011" + b"tail"
    executable.write_bytes(before)
    build_desktop.harden_executable(tmp_path, executable)
    assert executable.read_bytes() == before.replace(b"101100011", b"010000011")


def test_shortcut_icon_is_made_from_the_app_icon(tmp_path):
    build_desktop.install_icon(tmp_path)
    icon = (tmp_path / "realminute.ico").read_bytes()
    assert struct.unpack_from("<HHH", icon) == (0, 1, 4)
    sizes = []
    for index in range(4):
        width, height, _, _, _, bits, length, offset = struct.unpack_from("<BBBBHHII", icon, 6 + 16 * index)
        image = icon[offset:offset + length]
        assert image[:8] == b"\x89PNG\r\n\x1a\n" and len(image) == length and bits == 32
        size = struct.unpack_from(">I", image, 16)[0]
        assert (width or 256, height or 256) == (size, size)
        pixels = zlib.decompress(image[image.index(b"IDAT") + 4:-16])
        assert pixels[1:5] == b"\x18\x18\x1b\xff"
        sizes.append(size)
    assert sizes == [256, 64, 32, 16]


def test_installer_version_comes_from_the_packaged_server(tmp_path):
    package = tmp_path / "server/src/realminute"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text('"""x"""\n__version__ = "1.2.3"\n', encoding="utf-8")
    assert build_desktop.app_version(tmp_path) == "1.2.3"


@pytest.mark.skipif(shutil.which("makensis") is None, reason="makensis is not installed")
def test_installer_script_compiles(tmp_path):
    write(tmp_path / "payload", "INSTALL-TERMS-ko.txt")
    shutil.copy(Path(__file__).resolve().parents[1] / "apps/desktop/setup.nsi", tmp_path)
    (tmp_path / "remove.nsh").write_text("", encoding="utf-8")
    run = subprocess.run(["makensis", "-V2", "-WX", "-INPUTCHARSET", "UTF8", "setup.nsi"], cwd=tmp_path,
                         capture_output=True, text=True)
    assert run.returncode == 0, run.stdout + run.stderr


def _simulate_32bit_uninstaller_clsid_cleanup(registry, install):
    nsi = (Path(__file__).resolve().parents[1] / "apps/desktop/setup.nsi").read_text(encoding="utf-8")
    values = dict(re.findall(r'^!define (\w+) "(.*)"', nsi, re.M), INSTDIR=install)
    view, running, read = "32", [True], ""
    for line in nsi.split('Section "Uninstall"', 1)[1].split("SectionEnd", 1)[0].splitlines():
        line = re.sub(r"\$\{(\w+)\}|\$(INSTDIR)", lambda m: values.get(m[1] or m[2], m[0]), line.strip())
        words = re.findall(r'"([^"]*)"|(\S+)', line)
        words = [quoted or bare for quoted, bare in words]
        if words[:1] == ["${EndIf}"]:
            running.pop()
        elif words[:1] == ["${If}"]:
            assert words[1:3] == ["$0", "=="]
            running.append(running[-1] and read.lower() == words[3].lower())
        elif not running[-1] or not words:
            continue
        elif words[0] == "SetRegView":
            view = "32" if words[1] == "lastused" else words[1]
        elif words[0] == "ReadRegStr":
            read = registry.get((view, words[3]), "")
        elif words[0] == "DeleteRegKey" and words[2].startswith("Software\\Classes\\CLSID\\"):
            for key in [key for key in registry if key[0] == view and f"{key[1]}\\".startswith(f"{words[2]}\\")]:
                del registry[key]


@pytest.mark.parametrize("server, removed", [
    (r"C:\Apps\RealMinutePreview\RealMinute.exe", True),
    (r"c:\apps\realminutepreview\realminute.exe", True),
    (r"C:\Apps\RealMinute\RealMinute.exe", False),
])
def test_uninstall_removes_only_the_activator_key_this_install_made(server, removed):
    ours = r"Software\Classes\CLSID\{DF0CFFF6-3ABF-47B5-8AA9-01CE75C7DCB5}" + r"\LocalServer32"
    other = r"Software\Classes\CLSID\{00000000-0000-0000-0000-000000000000}\LocalServer32"
    registry = {("64", ours): server, ("64", other): r"C:\Other\other.exe"}
    _simulate_32bit_uninstaller_clsid_cleanup(registry, r"C:\Apps\RealMinutePreview")
    assert (("64", ours) not in registry) == removed
    assert ("64", other) in registry


class _Abort(Exception):
    pass


@dataclass
class _IfBlock:
    running: bool
    matched: bool
    outer_running: bool


class _Label(NamedTuple):
    line: int
    open_ifs: int


class _NsisInterpreter:

    def __init__(self, profile, pick=None):
        source = (Path(__file__).resolve().parents[1] / "apps/desktop/setup.nsi").read_text(encoding="utf-8")
        self.defines = dict(re.findall(r"^!define (\w+) (\S+)$", source, re.M), BST_CHECKED="1")
        self.functions = {
            name: [re.findall(r"""'[^']*'|"(?:\$\\"|[^"])*"|\S+""", line.strip()) for line in body.splitlines()
                   if line.strip() and not line.strip().startswith(";")]
            for name, body in re.findall(r"^Function (?:\$\{PREFIX\})?(\S+)\n(.*?)^FunctionEnd", source, re.M | re.S)}
        self.vars = {"LOCALAPPDATA": str(profile), "PLUGINSDIR": str(profile)}
        on_init = re.search(r"^Function \.onInit\n(.*?)^FunctionEnd", source, re.M | re.S)[1]
        self.init_calls = re.findall(r"^\s*Call (\S+)", on_init, re.M)
        before_files = source.split("\nSection\n", 1)[1].split("SetOutPath", 1)[0]
        self.section_calls = re.findall(r"^\s*Call (\S+)", before_files, re.M)
        uninstall = source.split('Section "Uninstall"', 1)[1].split("SectionEnd", 1)[0]
        self.remove_steps = [line.split() for line in uninstall.splitlines() if line.strip()]
        self.removal_started = False
        self.tasklist = iter([("0", "INFO: No tasks match.")] * 2)
        self.error_level = 0
        self.silent, self.app_files_replaced = False, False
        self.stack, self.files, self.error, self.pick = [], {}, False, pick
        self.radios, self.boxes, self.checked, self.texts, self.shown = [], [], set(), {}, []

    def value(self, word):
        if word[:1] in "\"'":
            word = word[1:-1]
        escapes = {"r": "\r", "n": "\n", "t": "\t", '"': '"'}

        def expand(m):
            if m[1]:
                return escapes[m[1]]
            if m[2]:
                return self.defines[m[2]]
            return self.vars.get(m[3], "")
        return re.sub(r"\$\\(.)|\$\{(\w+)\}|\$(\w+)", expand, word)

    def test(self, left, operator=None, right=None):
        if left == "${Silent}":
            return self.silent
        a, b = self.value(left), self.value(right)
        if operator == "S==":
            return a == b
        if operator in ("==", "!="):
            return (a.lower() == b.lower()) == (operator == "==")
        a, b = int(a or 0), int(b or 0)
        return {"=": a == b, "<": a < b, ">": a > b, "<=": a <= b, ">=": a >= b}[operator]

    def call(self, name):
        lines = self.functions[name]
        labels, depth = {}, 0
        for number, line in enumerate(lines):
            depth += (line[0] == "${If}") - (line[0] == "${EndIf}")
            if len(line) == 1 and line[0].endswith(":"):
                labels[line[0][:-1]] = _Label(number, depth)
        at, blocks = 0, []
        while at < len(lines):
            op, *args = lines[at]
            at += 1
            running = not blocks or blocks[-1].running
            if op == "${If}":
                met = running and self.test(*args)
                blocks.append(_IfBlock(met, met, running))
            elif op in ("${AndIf}", "${OrIf}"):
                block = blocks[-1]
                if block.outer_running:
                    block.running = ((block.running and self.test(*args)) if op == "${AndIf}"
                                     else (block.running or self.test(*args)))
                    block.matched = block.running
            elif op in ("${ElseIf}", "${Else}"):
                block = blocks[-1]
                block.running = block.outer_running and not block.matched and (op == "${Else}" or self.test(*args))
                block.matched = block.matched or block.running
            elif op == "${EndIf}":
                blocks.pop()
            elif running and not (op.endswith(":") and not args):
                target = self.step(op, args)
                if target == "Return":
                    return
                if target and target != "0":
                    at, open_ifs = labels[target]
                    blocks = [_IfBlock(True, True, True) for _ in range(open_ifs)]

    def step(self, op, args):
        out = args[0][1:] if args and args[0].startswith("$") else None
        if op == "StrCpy":
            text, rest = self.value(args[1]), [self.value(a) for a in args[2:]]
            start = int(rest[1]) if len(rest) > 1 else 0
            text = text[max(start + len(text), 0):] if start < 0 else text[start:]
            self.vars[out] = text[:int(rest[0])] if rest and rest[0] else text
        elif op == "StrLen":
            self.vars[out] = str(len(self.value(args[1])))
        elif op == "IntOp":
            a, b = (int(re.match(r"-?\d*", self.value(word))[0] or 0) for word in (args[1], args[3]))
            self.vars[out] = str({"+": a + b, "-": a - b}[args[2]])
        elif op == "IntFmt":
            assert self.value(args[1]) == "%c"
            self.vars[out] = chr(int(self.value(args[2])))
        elif op == "StrCmp":
            same = self.value(args[0]).lower() == self.value(args[1]).lower()
            return args[2] if same else (args[3] if len(args) > 3 else None)
        elif op == "Goto":
            return args[0]
        elif op == "Return":
            return "Return"
        elif op == "Push":
            self.stack.append(self.value(args[0]))
        elif op == "Pop":
            self.vars[out] = self.stack.pop()
        elif op == "Exch":
            if out:
                self.vars[out], self.stack[-1] = self.stack[-1], self.vars.get(out, "")
            else:
                other = -1 - int(args[0] if args else 1)
                self.stack[-1], self.stack[other] = self.stack[other], self.stack[-1]
        elif op == "Call":
            self.call(args[0].removeprefix("${PREFIX}"))
        elif op == "nsExec::ExecToStack":
            assert args[:-1] == ["/TIMEOUT=10000"]
            assert 'tasklist.exe" /FI "IMAGENAME eq RealMinute.exe"' in args[-1]
            status, output = next(self.tasklist)
            self.stack.extend([output, status])
        elif op == "SetErrorLevel":
            self.error_level = int(self.value(args[0]))
        elif op == "Abort":
            raise _Abort(self.shown[-1] if self.shown else "")
        elif op == "ClearErrors":
            self.error = False
        elif op == "IfErrors":
            return args[0] if self.error else (args[1] if len(args) > 1 else None)
        elif op == "IfFileExists":
            return args[1] if self.path(args[0]).exists() else args[2]
        elif op == "FileOpen":
            try:
                self.files[str(len(self.files) + 1)] = open(self.path(args[1]), args[2] + "b")
                self.vars[out] = str(len(self.files))
            except OSError:
                self.error = True
        elif op in ("FileRead", "FileReadByte"):
            stream = self.files[self.value(args[0])]
            data = stream.readline() if op == "FileRead" else stream.read(1)
            self.error = self.error or not data
            if data:
                self.vars[args[1][1:]] = data.decode("latin-1") if op == "FileRead" else str(data[0])
        elif op == "FileWrite":
            self.files[self.value(args[0])].write(self.value(args[1]).encode("latin-1"))
        elif op == "FileWriteByte":
            self.files[self.value(args[0])].write(bytes([int(self.value(args[1]))]))
        elif op == "FileClose":
            self.files[self.value(args[0])].close()
        elif op == "CreateDirectory":
            self.path(args[0]).mkdir(parents=True, exist_ok=True)
        elif op == "MessageBox":
            if self.silent and args[0] == "MB_ICONSTOP":
                assert args[-2:] == ["/SD", "IDOK"]
            self.shown.append(self.value(args[1]))
            if "IDOK" in args[2:-1] or args[-1].endswith("_ok"):
                return args[-1]
        elif op == "nsDialogs::Create":
            self.stack.append("dialog")
        elif op == "nsDialogs::Show":
            if self.pick is not None:
                self.checked -= set(self.radios)
                self.checked.add(self.radios[self.pick])
        elif op.startswith("${NSD_Create"):
            handle = f"control{len(self.texts)}"
            self.texts[handle] = self.value(args[4])
            self.shown.append(self.texts[handle])
            self.stack.append(handle)
            if "RadioButton" in op:
                self.radios.append(handle)
            if "Checkbox" in op:
                self.boxes.append(handle)
        elif op == "${NSD_Check}":
            self.checked.add(self.value(args[0]))
        elif op == "${NSD_GetState}":
            self.vars[args[1][1:]] = "1" if self.value(args[0]) in self.checked else "0"
        elif op == "${NSD_GetText}":
            self.vars[args[1][1:]] = self.texts[self.value(args[0])]
        elif op == "${NSD_SetText}":
            if self.silent and args[0] == "MB_ICONSTOP":
                assert args[-2:] == ["/SD", "IDOK"]
            self.shown.append(self.value(args[1]))
        else:
            assert op in ("InitPluginsDir", "EnableWindow", "${NSD_OnClick}"), f"unknown instruction: {op}"

    def path(self, word):
        return Path(self.value(word).replace("\\", "/"))

    def uninstall(self, screen):
        self.silent = not screen
        for step in self.functions["un.onInit"] + self.remove_steps:
            if step == ["Call", "un.CheckAppRunning"]:
                self.call("CheckAppRunning")
            elif step != ["SetShellVarContext", "current"]:
                self.removal_started = True
                return

    def install(self, screen):
        self.silent = not screen
        for name in self.init_calls:
            self.call(name)
        if screen:
            self.call("ModePageCreate")
            self.call("ModePageLeave")
        for name in self.section_calls:
            self.call(name)
        self.app_files_replaced = True
        self.call("WriteModeConfig")


@pytest.mark.parametrize("operation", ["install", "uninstall"])
@pytest.mark.parametrize("screen", [False, True], ids=["silent", "page"])
@pytest.mark.parametrize("late", [False, True], ids=["init", "before-files"])
@pytest.mark.parametrize("status, output, code, message", [
    ("0", '"REALMINUTE.EXE","123"', 3, "실행 중입니다"),
    ("1", "Access denied", 4, "확인할 수 없습니다"),
    ("error", "", 4, "확인할 수 없습니다"),
    ("timeout", "", 4, "확인할 수 없습니다"),
    ("0", "", 4, "확인할 수 없습니다"),
    ("0", "  \t\r\n ", 4, "확인할 수 없습니다"),
])
def test_tasklist_stops_before_changes(tmp_path, operation, screen, late, status, output, code, message):
    config = tmp_path / "RealMinute/Desktop/config/install-mode.json"
    config.parent.mkdir(parents=True)
    existing = '{"schema":1,"mode":"personal","server_port":19000}\n'
    config.write_text(existing, encoding="utf-8")
    installer = _NsisInterpreter(tmp_path)
    installer.tasklist = iter([("0", "INFO: No tasks match.")] * late + [(status, output)])
    with pytest.raises(_Abort, match=message):
        getattr(installer, operation)(screen)
    assert installer.error_level == code
    assert not installer.app_files_replaced and not installer.removal_started
    assert config.read_text(encoding="utf-8") == existing


@pytest.mark.parametrize("operation", ["install", "uninstall"])
@pytest.mark.parametrize("screen", [False, True])
def test_tasklist_localized_no_match_allows_changes(tmp_path, operation, screen):
    installer = _NsisInterpreter(tmp_path)
    installer.tasklist = iter([("0", "  정보: 지정한 조건에 일치하는 실행 중인 작업이 없습니다.\r\n")] * 2)
    getattr(installer, operation)(screen)
    assert installer.error_level == 0
    assert installer.removal_started if operation == "uninstall" else installer.app_files_replaced
    assert not list(installer.tasklist)


def _install_over(tmp_path, existing, screen, pick=None):
    config = tmp_path / "RealMinute/Desktop/config/install-mode.json"
    if existing is not None:
        config.parent.mkdir(parents=True)
        config.write_text(existing if isinstance(existing, str) else
                          json.dumps(existing, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    installer = _NsisInterpreter(tmp_path, pick)
    installer.install(screen)
    return json.loads(config.read_text(encoding="utf-8")), installer


_DATA_DIR = "D:\\\uD68C\uC758 \uC790\uB8CC\\meetings"
_EXISTING = {
    "personal": {"schema": 1, "mode": "personal", "external_access": False, "server_url": None},
    "enterprise-connect": {"schema": 1, "mode": "enterprise-connect", "external_access": False,
                           "server_url": "https://minutes.example:8443",
                           "login_origins": ["https://login.example", "https://sso.example"]},
}


@pytest.mark.parametrize("screen", [False, True], ids=["silent", "page"])
@pytest.mark.parametrize("port, data_dir", [(18877, None), (19000, _DATA_DIR)], ids=["defaults", "custom"])
@pytest.mark.parametrize("shared", [None, False, True], ids=["unset", "off", "shared"])
@pytest.mark.parametrize("mode", _EXISTING)
def test_update_keeps_the_existing_install_settings(tmp_path, mode, shared, port, data_dir, screen):
    existing = {**_EXISTING[mode], "server_port": port, "data_dir": data_dir}
    if shared is not None:
        existing["shared_pc_account"] = shared
    written, _ = _install_over(tmp_path, existing, screen)
    assert written == {**existing, "shared_pc_account": bool(shared)}


@pytest.mark.parametrize("screen", [False, True], ids=["silent", "page"])
def test_new_install_uses_this_pc_as_the_server(tmp_path, screen):
    written, _ = _install_over(tmp_path, None, screen)
    assert written == {"schema": 1, "mode": "personal", "shared_pc_account": False, "external_access": False,
                       "server_url": None, "server_port": 18877, "data_dir": None}


_HEAD = '"schema":1,"mode":"enterprise-connect","server_url":"https://minutes.example"'
_LOGIN, _EVIL = "https://login.example", "https://evil.example"


@pytest.mark.parametrize("screen", [False, True], ids=["silent", "page"])
@pytest.mark.parametrize("body, origins", [
    (f'"old_login_origins": ["{_EVIL}"]', []),
    (f'"LOGIN_ORIGINS": ["{_EVIL}"]', []),
    (f'"login_origins": ["{_EVIL}"],\n"login_origins": ["{_LOGIN}"]', [_LOGIN]),
    (f'"note":["{_EVIL}"],"login_origins":["{_LOGIN}"]', [_LOGIN]),
    (f'"login_origins":null,"note":["{_EVIL}"]', []),
    (f'"extra":{{"login_origins":["{_EVIL}"]}}', []),
    (f'"note":"login_origins","list":["{_EVIL}"]', []),
    (f'"login_origins":\n  [\n    "{_LOGIN}"\n  ]', [_LOGIN]),
    (f'"data_dir":"D:\\\\[a]","login_origins":["{_LOGIN}"]', [_LOGIN]),
], ids=["other-key", "other-case", "last-key-wins", "earlier-array", "null", "nested", "value-not-key",
        "next-line", "brackets-before"])
def test_update_allows_exactly_the_login_origins_the_app_allowed(tmp_path, body, origins, screen):
    written, _ = _install_over(tmp_path, "{" + _HEAD + "," + body + "}\n", screen)
    assert written["login_origins"] == origins


def test_update_refuses_an_address_list_packed_into_one_string(tmp_path):
    existing = "{" + _HEAD + f',"login_origins":["{_LOGIN},{_EVIL}"]}}\n'
    with pytest.raises(_Abort):
        _install_over(tmp_path, existing, screen=False)


def test_the_longest_list_the_screen_accepts_survives_the_next_update(tmp_path):
    origins = [f"https://login{number:03}.example" for number in range(20)]
    assert len(",".join(origins)) == 499
    first, _ = _install_over(tmp_path, {**_EXISTING["enterprise-connect"], "login_origins": origins}, screen=True)
    again = _NsisInterpreter(tmp_path)
    again.install(screen=False)
    config = tmp_path / "RealMinute/Desktop/config/install-mode.json"
    assert first["login_origins"] == json.loads(config.read_text(encoding="utf-8"))["login_origins"] == origins


@pytest.mark.parametrize("origin", ["https://\ub85c\uadf8\uc778.example", "https://a_b.example", r"https:\/\/login.example"],
                         ids=["unicode", "underscore", "escaped-slash"])
def test_silent_update_refuses_an_address_before_replacing_the_app(tmp_path, origin):
    config = tmp_path / "RealMinute/Desktop/config/install-mode.json"
    config.parent.mkdir(parents=True)
    existing = "{" + _HEAD + f',"login_origins":["{origin}"]}}\n'
    config.write_text(existing, encoding="utf-8")
    installer = _NsisInterpreter(tmp_path)
    with pytest.raises(_Abort):
        installer.install(screen=False)
    assert (installer.app_files_replaced, config.read_text(encoding="utf-8")) == (False, existing)


def test_update_keeps_the_port_from_a_one_line_config(tmp_path):
    existing = json.dumps({**_EXISTING["personal"], "shared_pc_account": True, "server_port": 19000})
    written, _ = _install_over(tmp_path, existing, False)
    assert (written["server_port"], written["shared_pc_account"]) == (19000, True)


@pytest.mark.parametrize("port", [0, 70000, "19000x", None])
def test_update_replaces_an_unusable_port_with_the_default(tmp_path, port):
    written, _ = _install_over(tmp_path, {**_EXISTING["personal"], "server_port": port}, False)
    assert written["server_port"] == 18877


@pytest.mark.parametrize("mode, pick, expected", [("personal", 1, "enterprise-connect"),
                                                  ("enterprise-connect", 0, "personal")])
def test_switching_mode_keeps_the_shared_pc_setting_and_port(tmp_path, mode, pick, expected):
    existing = {**_EXISTING[mode], "shared_pc_account": True, "server_port": 19000}
    if mode == "personal":
        existing["server_url"] = "https://minutes.example"
    written, _ = _install_over(tmp_path, existing, True, pick)
    assert (written["mode"], written["shared_pc_account"], written["server_port"]) == (expected, True, 19000)


@pytest.mark.parametrize("mode, shared", [(mode, shared) for mode in _EXISTING for shared in (False, True)])
def test_setup_page_offers_two_choices_and_no_shared_pc_option(tmp_path, mode, shared):
    _, installer = _install_over(tmp_path, {**_EXISTING[mode], "shared_pc_account": shared}, True)
    assert [installer.texts[radio].split(" (")[0] for radio in installer.radios] == [
        "\uC774 PC\uB97C \uC11C\uBC84\uB85C \uC0AC\uC6A9", "\uB2E4\uB978 \uC11C\uBC84\uC5D0 \uC811\uC18D"]
    assert installer.boxes == []
    for text in installer.shown:
        for word in ("\uAC1C\uC778\uC6A9", "\uAE30\uC5C5", "\uACF5\uC6A9 PC", "\uC900\uBE44 \uC911"):
            assert word not in text


@pytest.mark.parametrize("address", [
    "", "https://a.example https://b.example", "https://a.example?x=1", "https://user@a.example",
    "https://a\\b", "ftp://a.example", "https://", "https:///", "https://[::1", "https://[::1]x", "https://[::1]:",
    "https://a.example:", "https://:8443", "https://[zz]", "https://a_b.example", "https://a.example:x",
    "https://a.example:70000", "http://a.example", "https://a.example/path",
])
def test_setup_page_errors_do_not_name_an_enterprise(tmp_path, address):
    existing = {**_EXISTING["enterprise-connect"], "server_url": address}
    config = tmp_path / "RealMinute/Desktop/config/install-mode.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps(existing, indent=2), encoding="utf-8")
    installer = _NsisInterpreter(tmp_path, pick=1)
    with pytest.raises(_Abort) as refused:
        installer.install(True)
    assert "\uC11C\uBC84 \uC8FC\uC18C" in str(refused.value)
    assert "\uAE30\uC5C5" not in str(refused.value)


def test_unpinned_kordoc_zip_is_refused_before_extraction(tmp_path, monkeypatch):
    app, bundle = _kordoc_bundle(tmp_path, monkeypatch)
    with zipfile.ZipFile(bundle) as original:
        members = {name: original.read(name) for name in original.namelist() if name != "node_modules/cfb/LICENSE"}
    _zip(bundle, members)
    with pytest.raises(ValueError, match="hash mismatch"):
        build_desktop.install_kordoc(app, bundle)
    assert not list((app / "bin").iterdir())


@pytest.mark.parametrize("license_file", ["hayro-pdf.txt", "memchr.LICENSE"])
def test_kordoc_notice_separates_package_files_from_the_upstream_changelog(tmp_path, license_file):
    app = tmp_path / "resources/app"
    third_party = app / "bin/kordoc/THIRD_PARTY"
    third_party.mkdir(parents=True)
    for name in build_desktop.SHIPPED_TEXTS_NAMING_FILES:
        (app / name).write_text("notice", encoding="utf-8")
    (tmp_path / "INSTALL-TERMS-ko.txt").write_text("terms", encoding="utf-8")
    (app / build_desktop.KORDOC_NOTICE_NAME).write_text(
        f"rust/hayro-pdf/vendor/hayro-syntax/KORDOC-CHANGES.md): THIRD_PARTY/{license_file}", encoding="utf-8")
    license_path = third_party / license_file
    license_path.write_text("license", encoding="utf-8")
    build_desktop.require_referenced_files(tmp_path)
    license_path.write_bytes(b"")
    with pytest.raises(ValueError, match=re.escape(license_file)):
        build_desktop.require_referenced_files(tmp_path)


def test_windows_installer_entrypoint_loads_from_assembled_files(tmp_path, monkeypatch):
    app = _assemble_with_stand_in_inputs(tmp_path, monkeypatch)
    probe = """
const Module = require('node:module')
const load = Module._load
Module._load = function (name, ...args) {
  if (name === 'electron') return { app: {
    setPath () {}, requestSingleInstanceLock () { return false }, quit () { console.log('lock checked') }
  } }
  return load.call(this, name, ...args)
}
require(process.argv[1])
"""
    result = subprocess.run(["node", "-e", probe, str(app)], capture_output=True, text=True,
                            env={**os.environ, "LOCALAPPDATA": str(tmp_path), "REALMINUTE_DESKTOP_PLATFORM": "win32"})
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "lock checked"
