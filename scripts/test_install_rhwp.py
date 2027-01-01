import zipfile

import pytest

from scripts import install_rhwp


def _inputs(tmp_path, monkeypatch):
    archive = tmp_path / "rhwp.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("rhwp_bg.wasm", b"rebuilt")
    monkeypatch.setattr(install_rhwp, "RHWP_ZIP_SHA256", install_rhwp.digest(archive))
    package = tmp_path / "web/node_modules/@rhwp/core"
    package.mkdir(parents=True)
    (package / "from-npm.txt").write_text("npm")
    return archive, tmp_path / "web", package


def test_install_replaces_the_npm_package(tmp_path, monkeypatch):
    archive, web, package = _inputs(tmp_path, monkeypatch)
    install_rhwp.install(archive, web)
    assert [path.name for path in package.iterdir()] == ["rhwp_bg.wasm"]


def test_install_rejects_an_unpinned_zip_and_keeps_the_package(tmp_path, monkeypatch):
    archive, web, package = _inputs(tmp_path, monkeypatch)
    monkeypatch.setattr(install_rhwp, "RHWP_ZIP_SHA256", "0" * 64)
    with pytest.raises(ValueError, match="hash mismatch"):
        install_rhwp.install(archive, web)
    assert (package / "from-npm.txt").is_file()
