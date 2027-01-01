import itertools
import os

import pytest

from realminute import source_model, source_tools
from test_source_index import search
from test_source_model import MODEL, SHA, model_world as model_world


@pytest.mark.parametrize("semantic", [False, True])
@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs file modes")
def test_unreadable_model_survives_until_permissions_return(model_world, semantic):
    index = model_world.index
    index.connect(model_world.folder, semantic=semantic)
    index.model.parent.mkdir(parents=True)
    index.model.write_bytes(MODEL)
    index.model.chmod(0)
    try:
        index.round()
        assert index.model.exists() and not model_world.server.ranges
        assert index.state()["state"] == ("missing_model" if semantic else "ready")
    finally:
        if index.model.exists():
            index.model.chmod(0o600)
    index.round()
    assert index.model.read_bytes() == MODEL and not model_world.server.ranges
    assert index.state()["state"] == "ready"


@pytest.mark.parametrize("override", [False, True])
def test_offline_pin_does_not_require_download_settings(model_world, tmp_path, monkeypatch, override):
    monkeypatch.delenv(source_model.URL_ENV)
    monkeypatch.delenv(source_model.AUTO_ENV, raising=False)
    if not override:
        monkeypatch.delenv(source_model.SHA256_ENV)
        monkeypatch.setattr(source_model, "MODEL_SHA256", SHA)
    index = model_world.index
    index.connect(model_world.folder)
    incoming = tmp_path / "offline.gguf"
    incoming.write_bytes(MODEL)
    index.import_model(incoming)
    index.round()
    assert index.state()["state"] == "ready"
    incoming.write_bytes(b"other")
    with pytest.raises(source_model.Refused):
        index.import_model(incoming)
    assert index.model.read_bytes() == MODEL
    index.model.write_bytes(b"damaged")
    index.round()
    assert index.state()["state"] == "missing_model" and not model_world.server.ranges


def test_retry_with_partial_download_withdraws_meaning_search(model_world):
    index = model_world.index
    index.connect(model_world.folder)
    index.round()
    assert search(model_world, index)["results"]
    index.model.write_bytes(b"damaged")
    model_world.server._script = [("range", 0, 4096)]
    index.round()
    assert index.state()["state"] == "downloading"
    assert search(model_world, index) == {
        "status": "ok", "results": [], "warnings": [source_tools.SEARCH_WARNINGS["semantic_unavailable"]]}
    assert index.model.read_bytes() == b"damaged"
    index.round()
    assert search(model_world, index)["results"]


def test_download_sources_require_an_approved_address_and_pin():
    remote = source_model.MODEL_URL
    local = "http://127.0.0.1:8000/model"
    addresses = (remote, local, "https://unlisted.example/model", remote + "?other", "http://127.0.0.1:bad/")
    for url, pin, auto in itertools.product(addresses, ("", SHA, SHA[:-1]), ("0", "1")):
        env = {source_model.URL_ENV: url, source_model.SHA256_ENV: pin, source_model.AUTO_ENV: auto}
        allowed = url in (remote, local)
        assert source_model.valid_source(url, pin) == (allowed and pin == SHA)
        expected = pin or (source_model.MODEL_SHA256 if auto == "1" else "")
        assert source_model.source(env) == ((url, expected) if allowed and len(expected) == 64 else None)


def test_server_ignoring_range_finishes_on_full_response(model_world):
    server = model_world.server
    folder = model_world.index.model.parent
    server._script = [("full",), ("full",)]
    assert source_model.download(folder, server.url, SHA, limit=100)["done"] == 100
    assert source_model.download(folder, server.url, SHA, limit=100)["state"] == "ready"
    assert model_world.index.model.read_bytes() == MODEL
    assert server.ranges == ["", "bytes=100-"]


def test_failed_import_preserves_exact_download_offset(model_world, tmp_path):
    index = model_world.index
    index.connect(model_world.folder)
    model_world.server._script = [("range", 0, 4096)]
    index.round()
    incoming = tmp_path / "wrong.gguf"
    incoming.write_bytes(b"wrong")
    with pytest.raises(source_model.Refused):
        index.import_model(incoming)
    index.round()
    assert model_world.server.ranges == ["", "bytes=4096-"]
    assert index.model.read_bytes() == MODEL
