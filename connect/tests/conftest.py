"""Configure a separate synthetic shared glossary directory for every test.

server/tests/conftest.py points MINUTES_GLOSSARY_DIR at a scratch dir for the
whole pytest process, and the connector honors that variable (#310): a normal
adapter without --glossary-dir then shares that directory. Configure a local
scratch directory so byte-surgery tests keep their existing file assertions
without touching the host/XDG store. Default-resolution tests explicitly
clear the variable and provide synthetic XDG/home or host defaults.
"""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _default_glossary_dir_is_local(monkeypatch, tmp_path):
    monkeypatch.delenv("MINUTES_GLOSSARY_DIR", raising=False)
    monkeypatch.setenv("MINUTES_GLOSSARY_DIR", str(tmp_path / ".realminute"))
